# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
import io
import unittest

from mo2_vortex_bridge.requirement_resolver import resolve_profile_requirement_edges
from mo2_vortex_bridge.mod_order import vortex_rules_to_mo2_order

LOGGER = logging.getLogger("test.common-requirement-resolver")
LOGGER.addHandler(logging.NullHandler())


def _record(name, *, game="skyrimse", nexus_mod=None, nexus_file=None, file_version_id=None, version=None,
            plugin_files=None, page=None, file_requirements=None, plugin_masters=None,
            dependencies=None, dependencies_known=False, vortex_key=None):
    nexus_file_sidecar = dict(file_requirements or {})
    if file_version_id is not None:
        domain = "skyrimspecialedition" if game in {"skyrimse", "skyrimvr"} else game
        nexus_file_sidecar.setdefault("status", "fetched")
        nexus_file_sidecar.setdefault("gameDomain", domain)
        nexus_file_sidecar.setdefault("nexusFileId", str(nexus_file) if nexus_file is not None else None)
        nexus_file_sidecar["fileVersionId"] = str(file_version_id)
        nexus_file_sidecar.setdefault("fileVersion", {"id": str(file_version_id)})
        nexus_file_sidecar.setdefault("materializedStatus", "fetched")
        nexus_file_sidecar.setdefault("materializedRanges", {"dependencies": []})
        nexus_file_sidecar.setdefault("rangesStatus", "fetched")
        nexus_file_sidecar.setdefault("ranges", {"dependency_definitions": []})
    return {
        "name": name,
        "version": version,
        "identifiers": {
            "nexusModId": str(nexus_mod) if nexus_mod is not None else None,
            "nexusFileId": str(nexus_file) if nexus_file is not None else None,
            "other": {"gameId": game},
        },
        "extensions": {"vortex": {
            "provenance": {"gameId": game, **({"vortexModKey": vortex_key} if vortex_key else {})},
            "vortexModKey": vortex_key,
            "dependenciesKnown": dependencies_known,
        }},
        "dependencies": list(dependencies or []),
        "pluginFiles": list(plugin_files or []),
        "nexusModPageRequirements": page or {},
        "nexusFileRequirements": nexus_file_sidecar,
        "pluginMasterDependencies": list(plugin_masters or []),
    }


class CommonRequirementResolverTests(unittest.TestCase):
    def test_mod_page_requirement_resolves_unique_active_target_without_version(self):
        mods = {
            "target": _record("Core Mod", nexus_mod=101, version=None),
            "owner": _record("Patch Mod", nexus_mod=202, page={
                "status": "fetched", "gameId": "1", "nexusRequirements": [{
                    "gameId": "1", "modId": "101", "modName": "Core Mod",
                    "externalRequirement": False,
                }],
            }),
        }
        edges, report = resolve_profile_requirement_edges(
            mods, {"target", "owner"}, {"target", "owner"}, "skyrimse", LOGGER,
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("target", "owner")])
        self.assertEqual(report["counts"]["nexus_mod_page.resolved"], 1)
        self.assertIsNone(mods["owner"]["nexusModPageRequirements"]["nexusRequirements"][0].get("targetModRef"))

    def test_skyrimse_selection_excludes_skyrimvr_even_when_nexus_mod_id_matches(self):
        mods = {
            "se-target": _record("Core SE", game="skyrimse", nexus_mod=101),
            "vr-target": _record("Core VR", game="skyrimvr", nexus_mod=101),
            "owner": _record("Patch SE", game="skyrimse", nexus_mod=202, page={
                "status": "fetched", "gameId": "1", "nexusRequirements": [{
                    "gameId": "1", "modId": "101", "modName": "Core",
                    "externalRequirement": False,
                }],
            }),
        }
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("se-target", "owner")])
        self.assertNotIn("vr-target", report["records"][0].get("candidateModRefs", []))

    def test_primary_file_lookup_disambiguates_same_nexus_mod_page(self):
        mods = {
            "main": _record("Page Main", nexus_mod=101, nexus_file=501, page={
                "primaryFileLookupStatus": "fetched", "primaryFileIds": ["501"],
            }),
            "optional": _record("Page Optional", nexus_mod=101, nexus_file=502, page={
                "primaryFileLookupStatus": "fetched", "primaryFileIds": ["501"],
            }),
            "owner": _record("Patch", nexus_mod=202, page={
                "status": "fetched", "gameId": "1", "nexusRequirements": [{
                    "gameId": "1", "modId": "101", "modName": "Page",
                    "externalRequirement": False,
                }],
            }),
        }
        edges, _report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("main", "owner")])

    def test_nexus_file_id_has_priority_over_mod_uid_name_and_mod_id(self):
        target_main = _record("Page Main", nexus_mod=101, nexus_file=501, page={
            "gameId": "1", "modUid": "global-mod-101", "mod": {"name": "Target Page"},
            "nexusModFiles": [{"fileId": "501", "modUid": "global-mod-101", "name": "Main.7z", "category": "MAIN"}],
        })
        target_optional = _record("Page Optional", nexus_mod=101, nexus_file=502, page={
            "gameId": "1", "modUid": "global-mod-101", "mod": {"name": "Target Page"},
            "nexusModFiles": [{"fileId": "502", "modUid": "global-mod-101", "name": "Optional.7z", "category": "OPTIONAL"}],
        })
        owner = _record("Patch", nexus_mod=202, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "fileId": "502", "modUid": "global-mod-101",
                "name": "Target Page", "modId": "101", "modName": "Target Page",
                "externalRequirement": False,
            }],
        })
        edges, report = resolve_profile_requirement_edges(
            {"main": target_main, "optional": target_optional, "owner": owner},
            {"main", "optional", "owner"}, {"main", "optional", "owner"},
            "skyrimse", LOGGER,
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("optional", "owner")])
        resolved = next(item for item in report["records"] if item["ownerModRef"] == "owner")
        self.assertIn("identity_priority=nexus_file_id", resolved["identity"])

    def test_name_precedes_nexus_mod_id_and_mod_uid(self):
        named_target = _record("Name Target", nexus_mod=101, nexus_file=501, page={
            "gameId": "1", "modUid": "global-uid-name", "mod": {"name": "Name Target"},
        })
        id_target = _record("ID Target", nexus_mod=999, nexus_file=999, page={
            "gameId": "1", "modUid": "global-uid-id", "mod": {"name": "ID Target"},
        })
        owner = _record("Patch", nexus_mod=202, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "name": "Name Target", "modName": "Wrong legacy name",
                "modId": "999", "modUid": "global-uid-id", "externalRequirement": False,
            }],
        })
        edges, _report = resolve_profile_requirement_edges(
            {"named": named_target, "id": id_target, "owner": owner},
            {"named", "id", "owner"}, {"named", "id", "owner"},
            "skyrimse", LOGGER,
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("named", "owner")])

    def test_nexus_mod_id_precedes_mod_uid(self):
        uid_target = _record("UID Target", nexus_mod=101, nexus_file=501, page={
            "gameId": "1", "modUid": "global-uid-101", "mod": {"name": "UID Target"},
        })
        id_target = _record("ID Target", nexus_mod=999, nexus_file=999, page={
            "gameId": "1", "modUid": "global-uid-999", "mod": {"name": "ID Target"},
        })
        owner = _record("Patch", nexus_mod=202, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "name": "No exact name match",
                "modUid": "global-uid-101", "modId": "999", "modName": "No exact name match",
                "externalRequirement": False,
            }],
        })
        edges, _report = resolve_profile_requirement_edges(
            {"uid": uid_target, "id": id_target, "owner": owner},
            {"uid", "id", "owner"}, {"uid", "id", "owner"},
            "skyrimse", LOGGER,
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("id", "owner")])

    def test_mod_uid_is_final_fallback_when_nexus_mod_id_does_not_match(self):
        uid_target = _record("UID Target", nexus_mod=101, nexus_file=501, page={
            "gameId": "1", "modUid": "global-uid-101", "mod": {"name": "UID Target"},
        })
        owner = _record("Patch", nexus_mod=202, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "name": "No exact name match", "modName": "No exact name match",
                "modId": "999", "modUid": "global-uid-101", "externalRequirement": False,
            }],
        })
        edges, report = resolve_profile_requirement_edges(
            {"uid": uid_target, "owner": owner},
            {"uid", "owner"}, {"uid", "owner"}, "skyrimse", LOGGER,
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("uid", "owner")])
        resolved = next(item for item in report["records"] if item["ownerModRef"] == "owner")
        self.assertIn("identity_priority=mod_uid", resolved["identity"])

    def test_file_id_can_resolve_without_nexus_mod_id(self):
        target = _record("Target File", nexus_mod=101, nexus_file=501)
        owner = _record("Patch", nexus_mod=202, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "fileId": "501", "externalRequirement": False,
            }],
        })
        edges, _report = resolve_profile_requirement_edges(
            {"target": target, "owner": owner},
            {"target", "owner"}, {"target", "owner"}, "skyrimse", LOGGER,
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("target", "owner")])

    def test_unique_nexus_main_category_disambiguates_page_variants(self):
        main = _record("Page Main", nexus_mod=101, nexus_file=501, page={
            "gameId": "1", "modUid": "global-uid-101", "mod": {"name": "Page"},
            "nexusModFiles": [{"fileId": "501", "modUid": "global-uid-101", "name": "Page Main.7z", "category": "MAIN"}],
        })
        optional = _record("Page Optional", nexus_mod=101, nexus_file=502, page={
            "gameId": "1", "modUid": "global-uid-101", "mod": {"name": "Page"},
            "nexusModFiles": [{"fileId": "502", "modUid": "global-uid-101", "name": "Page Optional.7z", "category": "OPTIONAL"}],
        })
        owner = _record("Patch", nexus_mod=202, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "101", "modName": "Page", "externalRequirement": False,
            }],
        })
        edges, _report = resolve_profile_requirement_edges(
            {"main": main, "optional": optional, "owner": owner},
            {"main", "optional", "owner"}, {"main", "optional", "owner"},
            "skyrimse", LOGGER,
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("main", "owner")])

    def test_duplicate_page_target_report_includes_secondary_file_identities(self):
        core = _record("HIMBO Core", nexus_mod=46311, nexus_file=728971, page={
            "primaryFileLookupStatus": "fetched", "primaryFileIds": ["728971", "731729"],
        })
        core["archive"] = "01b HIMBO Core-46311-5-8.7z"
        core["identifiers"]["other"]["vortexModKey"] = "vortex-himbo-core"
        refits = _record("HIMBO Refits", nexus_mod=46311, nexus_file=731729, page={
            "primaryFileLookupStatus": "fetched", "primaryFileIds": ["728971", "731729"],
        })
        refits["archive"] = "02 HIMBO Refits-46311-5-8a.7z"
        refits["identifiers"]["other"]["vortexModKey"] = "vortex-himbo-refits"
        owner = _record("Dependent", nexus_mod=202, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "46311", "modName": "HIMBO",
                "externalRequirement": False,
            }],
        })
        edges, report = resolve_profile_requirement_edges(
            {"core": core, "refits": refits, "owner": owner},
            {"core", "refits", "owner"}, {"core", "refits", "owner"},
            "skyrimse", LOGGER,
        )
        self.assertEqual(edges, [])
        unresolved = next(item for item in report["records"]
                          if item["source"] == "nexus_mod_page" and item["ownerModRef"] == "owner")
        self.assertIn("file_id=728971", unresolved["identity"])
        self.assertIn("file_id=731729", unresolved["identity"])
        self.assertIn("archive=01b HIMBO Core-46311-5-8.7z", unresolved["identity"])
        self.assertIn("vortex_key=vortex-himbo-refits", unresolved["identity"])

    def test_file_requirement_uses_current_exact_file_and_accepts_missing_version(self):
        mods = {
            "target": _record("File Dependency", nexus_mod=101, nexus_file=501, file_version_id=9001, version=None),
            "owner": _record("Installed Patch", nexus_mod=202, nexus_file=601, file_version_id=9002, file_requirements={
                "status": "fetched", "gameDomain": "skyrimspecialedition", "nexusFileId": "601",
                "materializedRanges": {"dependencies": [{
                    "definition_id": "definition-1", "mod_id": "101", "version_id": "9001", "mod_file_id": "55",
                }]},
            }),
        }
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("target", "owner")])
        self.assertEqual(report["counts"]["nexus_file.resolved"], 1)

    def test_file_requirement_alternatives_are_or_and_only_unique_active_is_used(self):
        target = _record("Alternative A", nexus_mod=101, nexus_file=501, file_version_id=9001)
        inactive = _record("Alternative B", nexus_mod=102, nexus_file=502, file_version_id=9002)
        owner = _record("Dependent", nexus_mod=202, nexus_file=601, file_version_id=9003, file_requirements={
            "status": "fetched", "gameDomain": "skyrimspecialedition", "nexusFileId": "601",
            "materializedRanges": {"dependencies": [
                {"definition_id": "or-1", "mod_id": "101", "version_id": "9001", "mod_file_id": "55"},
                {"definition_id": "or-1", "mod_id": "102", "version_id": "9002", "mod_file_id": "66"},
            ]},
        })
        mods = {"a": target, "b": inactive, "owner": owner}
        edges, _report = resolve_profile_requirement_edges(
            mods, {"a", "owner"}, {"a", "owner"}, "skyrimse", LOGGER,
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("a", "owner")])
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
        )
        self.assertEqual(edges, [])
        self.assertEqual(report["counts"]["skip.ambiguous_active_target"], 1)


    def test_one_transferred_or_alternative_can_resolve_when_other_active_alternative_is_not_transferred(self):
        mods = {
            "a": _record("Alternative A", nexus_mod=101, nexus_file=501, file_version_id=9001),
            "b": _record("Alternative B", nexus_mod=102, nexus_file=502, file_version_id=9002),
            "owner": _record("Dependent", nexus_mod=202, nexus_file=601, file_version_id=9003,
                             file_requirements={
                "status": "fetched", "gameDomain": "skyrimspecialedition", "nexusFileId": "601",
                "materializedRanges": {"dependencies": [
                    {"definition_id": "or-1", "mod_id": "101", "version_id": "9001", "mod_file_id": "55"},
                    {"definition_id": "or-1", "mod_id": "102", "version_id": "9002", "mod_file_id": "66"},
                ]},
            }),
        }
        edges, _report = resolve_profile_requirement_edges(
            mods, set(mods), {"a", "owner"}, "skyrimse", LOGGER,
        )
        self.assertEqual([(edge["requiredModRef"], edge["requiringModRef"]) for edge in edges],
                         [("a", "owner")])

    def test_stale_or_unverifiable_owner_file_identity_never_creates_edge(self):
        mods = {
            "target": _record("Core", nexus_mod=101, nexus_file=501, file_version_id=9001),
            "owner": _record("Patch", nexus_mod=202, nexus_file=602, file_version_id=9002, file_requirements={
                "status": "fetched", "gameDomain": "skyrimspecialedition", "nexusFileId": "601",
                "materializedRanges": {"dependencies": [{
                    "definition_id": "def-1", "mod_id": "101", "version_id": "9001", "mod_file_id": "55",
                }]},
            }),
        }
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
        )
        self.assertEqual(edges, [])
        self.assertEqual(report["counts"]["skip.stale_owner_file_version"], 1)

    def test_same_owner_exact_nexus_file_dependency_disambiguates_page_requirement(self):
        core = _record("HIMBO Core", nexus_mod=46311, nexus_file=728971,
                       file_version_id=9001, page={
            "gameId": "1", "mod": {"name": "Highly Improved Male Body Overhaul -HIMBO-"},
        })
        refits = _record("HIMBO Refits", nexus_mod=46311, nexus_file=731729,
                         file_version_id=9002, page={
            "gameId": "1", "mod": {"name": "Highly Improved Male Body Overhaul -HIMBO-"},
        })
        owner = _record(
            "BnP Male Skin", nexus_mod=65402, nexus_file=654021, file_version_id=9003,
            page={"status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "46311",
                "modName": "Highly Improved Male Body Overhaul -HIMBO-",
                "externalRequirement": False,
            }]},
            file_requirements={
                "status": "fetched", "gameDomain": "skyrimspecialedition", "nexusFileId": "654021",
                "materializedRanges": {"dependencies": [{
                    "definition_id": "himbo-file", "mod_id": "46311",
                    "version_id": "9002", "mod_file_id": "99",
                }]},
            },
        )
        mods = {"core": core, "refits": refits, "owner": owner}
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
        )
        page_edge = next(edge for edge in edges if edge["source"] == "nexus_mod_page")
        self.assertEqual((page_edge["requiredModRef"], page_edge["requiringModRef"]),
                         ("refits", "owner"))
        self.assertEqual(page_edge["resolutionMethod"], "same_owner_dependency_corroboration")
        page_report = next(item for item in report["records"]
                           if item["source"] == "nexus_mod_page")
        self.assertEqual(page_report["status"], "resolved")
        self.assertEqual(page_report["candidateModRefs"], ["refits"])
        self.assertEqual(page_report["corroboratingEvidence"][0]["source"], "nexus_file")
        self.assertEqual(report["counts"]["nexus_mod_page.resolved_by_same_owner_dependency"], 1)
        self.assertEqual(report["counts"]["skip.ambiguous_active_target"], 0)

    def test_same_owner_native_requires_edge_disambiguates_page_requirement(self):
        core = _record("HIMBO Core", nexus_mod=46311, nexus_file=728971)
        refits = _record("HIMBO Refits", nexus_mod=46311, nexus_file=731729)
        owner = _record("BnP Male Skin", nexus_mod=65402, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "46311", "modName": "HIMBO",
                "externalRequirement": False,
            }],
        })
        mods = {"core": core, "refits": refits, "owner": owner}
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
            corroborating_dependency_edges=[{
                "source": "vortex_requires", "requiredModRef": "refits",
                "requiringModRef": "owner", "identity": "native-pointer-to-refits",
            }],
        )
        page_edge = next(edge for edge in edges if edge["source"] == "nexus_mod_page")
        self.assertEqual(page_edge["requiredModRef"], "refits")
        self.assertEqual(page_edge["resolutionMethod"], "same_owner_dependency_corroboration")
        self.assertEqual(report["counts"]["nexus_mod_page.resolved"], 1)

    def test_same_owner_vortex_before_rule_exact_active_target_disambiguates_page_requirement(self):
        core = _record("HIMBO Core", nexus_mod=46311, nexus_file=728971)
        refits = _record("HIMBO Refits", nexus_mod=46311, nexus_file=731729)
        owner = _record("BnP Male Skin", nexus_mod=65402, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "46311", "modName": "HIMBO",
                "externalRequirement": False,
            }],
        })
        core["extensions"]["vortex"]["vortexModKey"] = "active-himbo-core-vortex-key"
        owner["extensions"]["vortex"]["modRules"] = [{
            "type": "before", "reference": {"id": "active-himbo-core-vortex-key"},
        }]
        mods = {"core": core, "refits": refits, "owner": owner}
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
        )
        page_edge = next(edge for edge in edges if edge["source"] == "nexus_mod_page")
        self.assertEqual(page_edge["requiredModRef"], "core")
        self.assertEqual(page_edge["resolutionMethod"], "same_owner_dependency_corroboration")
        self.assertEqual(page_edge["corroboratingEvidence"][0]["source"], "vortex_order_rule")

    def test_reciprocal_vortex_after_rule_with_nested_active_vortex_key_disambiguates_page_requirement(self):
        core = _record("HIMBO Core", nexus_mod=46311, nexus_file=728971)
        refits = _record("HIMBO Refits", nexus_mod=46311, nexus_file=731729)
        owner = _record("BnP Male Skin", nexus_mod=65402, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "46311", "modName": "HIMBO",
                "externalRequirement": False,
            }],
        })
        owner["extensions"]["vortex"]["vortexModKey"] = "active-bnp-vortex-key"
        core["extensions"]["vortex"]["modRules"] = [{
            "type": "after", "reference": {"id": "active-bnp-vortex-key"},
        }]
        mods = {"core": core, "refits": refits, "owner": owner}
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
        )
        page_edge = next(edge for edge in edges if edge["source"] == "nexus_mod_page")
        self.assertEqual(page_edge["requiredModRef"], "core")
        self.assertEqual(page_edge["corroboratingEvidence"][0]["source"], "vortex_order_rule")
        self.assertIn("candidate_rule:after:exact_active_vortex_id",
                      page_edge["corroboratingEvidence"][0]["identity"])

    def test_stale_vortex_order_rule_reference_does_not_disambiguate_active_candidate(self):
        core = _record("HIMBO Core", nexus_mod=46311, nexus_file=728971)
        refits = _record("HIMBO Refits", nexus_mod=46311, nexus_file=731729)
        owner = _record("BnP Male Skin", nexus_mod=65402, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "46311", "modName": "HIMBO",
                "externalRequirement": False,
            }],
        })
        owner["extensions"]["vortex"]["modRules"] = [{"type": "before", "reference": {
            "idHint": "old-HIMBO-Core-46311-5-5-1745481184",
            "logicalFileName": "01) HIMBO V5 - Core",
            "fileMD5": "old-archive-md5",
        }}]
        mods = {"core": core, "refits": refits, "owner": owner}
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
        )
        page_report = next(item for item in report["records"] if item["source"] == "nexus_mod_page")
        self.assertEqual(page_report["status"], "unresolved")
        self.assertEqual(page_report["corroborationDiagnostics"]["status"],
                         "owner_rules_present_but_inapplicable")
        self.assertFalse(any(edge["source"] == "nexus_mod_page" for edge in edges))

    def test_ambiguous_page_requirement_logs_each_candidate_and_no_evidence_reason(self):
        candidates = {
            "core": _record("HIMBO Core", nexus_mod=46311, nexus_file=728971, page={
                "gameId": "1", "modUid": "7318624318695",
                "mod": {"name": "Highly Improved Male Body Overhaul -HIMBO-"},
                "nexusModFiles": [{
                    "fileId": "728971", "uid": "file-uid-core",
                    "modUid": "7318624318695", "name": "01b) HIMBO V5 - Core",
                    "category": "MAIN", "categoryId": 1, "version": "5.8",
                }],
            }),
            "refits": _record("HIMBO Refits", nexus_mod=46311, nexus_file=731729, page={
                "gameId": "1", "modUid": "7318624318695",
                "mod": {"name": "Highly Improved Male Body Overhaul -HIMBO-"},
                "nexusModFiles": [{
                    "fileId": "731729", "uid": "file-uid-refits",
                    "modUid": "7318624318695", "name": "02) HIMBO V5 - BG-DG-DB Refits",
                    "category": "MAIN", "categoryId": 1, "version": "5.8a",
                }],
            }),
        }
        owner = _record("BnP Male Skin", nexus_mod=65402, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "46311", "modName": "Highly Improved Male Body Overhaul -HIMBO-",
                "externalRequirement": False,
            }],
        })
        mods = {**candidates, "owner": owner}
        log_stream = io.StringIO()
        diagnostic_logger = logging.getLogger("test.common-requirement-resolver.diagnostics")
        diagnostic_logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(log_stream)
        diagnostic_logger.addHandler(handler)
        try:
            edges, report = resolve_profile_requirement_edges(
                mods, set(mods), set(mods), "skyrimse", diagnostic_logger,
            )
        finally:
            diagnostic_logger.removeHandler(handler)
            handler.close()
        page_report = next(item for item in report["records"] if item["source"] == "nexus_mod_page")
        diag = page_report["corroborationDiagnostics"]
        self.assertEqual(page_report["status"], "unresolved")
        self.assertEqual(diag["status"], "no_resolved_same_owner_dependency_evidence")
        self.assertEqual(diag["candidateCount"], 2)
        self.assertEqual(diag["ownerResolvedEvidenceCount"], 0)
        by_ref = {item["candidateModRef"]: item for item in diag["candidateChecks"]}
        self.assertEqual(by_ref["core"]["fileId"], "728971")
        self.assertEqual(by_ref["core"]["fileUid"], "file-uid-core")
        self.assertEqual(by_ref["refits"]["fileName"], "02) HIMBO V5 - BG-DG-DB Refits")
        self.assertEqual(by_ref["refits"]["matchedSources"], [])
        self.assertFalse(any(edge["source"] == "nexus_mod_page" for edge in edges))
        emitted_log = log_stream.getvalue()
        self.assertIn("corroboration=no_resolved_same_owner_dependency_evidence", emitted_log)
        self.assertIn("Requirement resolver corroboration candidate:", emitted_log)
        self.assertIn("file_uid=file-uid-core", emitted_log)
        self.assertIn("file_name='02) HIMBO V5 - BG-DG-DB Refits'", emitted_log)

    def test_ambiguous_page_diagnostic_reports_unresolved_same_owner_rules(self):
        mods = {
            "core": _record("HIMBO Core", nexus_mod=46311, nexus_file=728971),
            "refits": _record("HIMBO Refits", nexus_mod=46311, nexus_file=731729),
            "owner": _record("BnP Male Skin", nexus_mod=65402, page={
                "status": "fetched", "gameId": "1", "nexusRequirements": [{
                    "gameId": "1", "modId": "46311", "modName": "HIMBO",
                    "externalRequirement": False,
                }],
            }),
        }
        _edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
            corroborating_dependency_diagnostics=[{
                "source": "vortex_requires", "requiringModRef": "owner",
                "status": "unresolved", "reason": "ambiguous_matching_result",
                "identity": "source_name=HIMBO;source_version=-",
                "candidateModRefs": ["core", "refits"],
            }],
        )
        page_report = next(item for item in report["records"] if item["source"] == "nexus_mod_page")
        diag = page_report["corroborationDiagnostics"]
        self.assertEqual(diag["status"], "owner_rules_present_but_unresolved")
        self.assertEqual(len(diag["ownerRuleDiagnostics"]), 1)
        self.assertEqual(diag["ownerUnresolvedRuleCount"], 1)
        self.assertEqual(diag["ownerRuleDiagnostics"][0]["source"], "vortex_requires")
        self.assertEqual(diag["ownerRuleDiagnostics"][0]["candidateModRefs"], ["core", "refits"])

    def test_conflicting_same_owner_dependency_evidence_does_not_disambiguate_page(self):
        core = _record("HIMBO Core", nexus_mod=46311, nexus_file=728971, file_version_id=9001)
        refits = _record("HIMBO Refits", nexus_mod=46311, nexus_file=731729, file_version_id=9002)
        owner = _record(
            "BnP Male Skin", nexus_mod=65402, nexus_file=654021, file_version_id=9003,
            page={"status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "46311", "modName": "HIMBO",
                "externalRequirement": False,
            }]},
            file_requirements={
                "status": "fetched", "gameDomain": "skyrimspecialedition", "nexusFileId": "654021",
                "materializedRanges": {"dependencies": [
                    {"definition_id": "core-required", "mod_id": "46311", "version_id": "9001", "mod_file_id": "11"},
                    {"definition_id": "refits-required", "mod_id": "46311", "version_id": "9002", "mod_file_id": "12"},
                ]},
            },
        )
        mods = {"core": core, "refits": refits, "owner": owner}
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
        )
        page_report = next(item for item in report["records"]
                           if item["source"] == "nexus_mod_page")
        self.assertEqual(page_report["status"], "unresolved")
        self.assertEqual(page_report["reason"], "ambiguous_active_target")
        self.assertNotIn("resolutionMethod", page_report)
        self.assertEqual(
            page_report["corroborationDiagnostics"]["status"],
            "conflicting_candidate_evidence",
        )
        self.assertFalse(any(edge["source"] == "nexus_mod_page" for edge in edges))
        self.assertEqual(report["counts"]["skip.ambiguous_active_target"], 1)

    def test_loot_userlist_req_adds_offline_requires_but_after_is_only_ordering(self):
        mods = {
            "core": _record("Core Mod", plugin_files=["Core.esm"]),
            "patch": _record("Patch Mod", plugin_files=["Patch.esp"]),
        }
        loot = {"plugins": [
            {"name": "Patch.esp", "req": ["Core.esm"], "after": ["VisualOnly.esp"]},
            {"name": "VisualOnly.esp", "after": ["Core.esm"]},
        ]}
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
            enabled_plugin_names={"core.esm", "patch.esp"}, loot_userlist=loot,
        )
        self.assertEqual(
            [(edge["source"], edge["requiredModRef"], edge["requiringModRef"]) for edge in edges],
            [("loot_userlist_req", "core", "patch")],
        )
        self.assertEqual(report["counts"]["loot_userlist_req.resolved"], 1)

    def test_loot_userlist_conditional_regex_and_disabled_rules_are_not_hard_dependencies(self):
        mods = {
            "core": _record("Core Mod", plugin_files=["Core.esm"]),
            "patch": _record("Patch Mod", plugin_files=["Patch.esp"]),
        }
        loot = {"plugins": [
            {"name": "Patch.esp", "req": [
                {"name": "Core.esm", "condition": 'file("Other.esp")'},
                "Core.*.esm",
            ]},
            {"name": "Disabled.esp", "enabled": False, "req": ["Core.esm"]},
        ]}
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
            enabled_plugin_names={"core.esm", "patch.esp"}, loot_userlist=loot,
        )
        self.assertEqual(edges, [])
        self.assertEqual(report["counts"]["skip.conditional_req_not_evaluated"], 1)
        self.assertEqual(report["counts"]["skip.regex_or_invalid_req_name_not_resolved"], 1)

    def test_loot_userlist_requirement_reports_inactive_target_instead_of_guessing(self):
        mods = {
            "core": _record("Core Mod", plugin_files=["Core.esm"]),
            "patch": _record("Patch Mod", plugin_files=["Patch.esp"]),
        }
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
            enabled_plugin_names={"patch.esp"},
            loot_userlist={"plugins": [{"name": "Patch.esp", "req": ["Core.esm"]}]},
        )
        self.assertEqual(edges, [])
        entry = next(item for item in report["records"] if item["source"] == "loot_userlist_req")
        self.assertEqual(entry["reason"], "required_plugin_not_active")
        self.assertEqual(entry["candidateModRefs"], ["core"])

    def test_loot_userlist_requirement_keeps_duplicate_plugin_owners_ambiguous(self):
        mods = {
            "core-a": _record("Core A", plugin_files=["Core.esm"]),
            "core-b": _record("Core B", plugin_files=["Core.esm"]),
            "patch": _record("Patch Mod", plugin_files=["Patch.esp"]),
        }
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
            enabled_plugin_names={"core.esm", "patch.esp"},
            loot_userlist={"plugins": [{"name": "Patch.esp", "req": ["Core.esm"]}]},
        )
        self.assertEqual(edges, [])
        entry = next(item for item in report["records"] if item["source"] == "loot_userlist_req")
        self.assertEqual(entry["reason"], "ambiguous_active_target")
        self.assertEqual(entry["candidateModRefs"], ["core-a", "core-b"])

    def test_plugin_master_uses_exact_filename_and_skips_game_master(self):
        mods = {
            "base": _record("Base Mod", plugin_files=["Data/Core.esm"]),
            "patch": _record("Patch Mod", plugin_files=["Patch.esp"], plugin_masters=[{
                "pluginFile": "Patch.esp", "masters": ["Skyrim.esm", "Data/Core.esm"],
            }]),
        }
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
            enabled_plugin_names={"patch.esp", "core.esm"},
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("base", "patch")])
        self.assertEqual(report["counts"]["plugin_master.ignored"], 1)


    def test_plugin_master_inside_same_mod_is_internal_not_ambiguous_cross_mod_edge(self):
        # Devious Devices packages can contain Assets/Integration/Expansion and
        # plugins which reference them. Another active package may ship copies
        # of those same plugin filenames; that must not turn the local master
        # reference into a false dependency on the other package.
        mods = {
            "dd-ng": _record(
                "Devious Devices NG",
                plugin_files=["Devious Devices - Assets.esm", "Devious Devices - Contraptions.esm"],
                plugin_masters=[{
                    "pluginFile": "Devious Devices - Contraptions.esm",
                    "masters": ["Devious Devices - Assets.esm"],
                }],
            ),
            "dd-se": _record(
                "Devious Devices SE-AE-VR",
                plugin_files=["Devious Devices - Assets.esm", "Devious Devices - Contraptions.esm"],
            ),
        }
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
            enabled_plugin_names={
                "devious devices - assets.esm",
                "devious devices - contraptions.esm",
            },
        )
        self.assertEqual(edges, [])
        self.assertEqual(report["counts"]["plugin_master.ignored"], 1)
        self.assertEqual(report["counts"]["skip.master_provided_within_same_mod"], 1)

    def test_empty_nexus_file_requirements_do_not_skip_plugin_master_resolution(self):
        required = _record("Master Owner", plugin_files=["Data/Core.esm"], nexus_mod=101,
                           nexus_file=501, file_version_id=9001)
        owner = _record("Plugin Patch", plugin_files=["Patch.esp"], nexus_mod=202,
                        nexus_file=601, file_version_id=9002,
                        plugin_masters=[{"pluginFile": "Patch.esp", "masters": ["Core.esm"]}])
        edges, report = resolve_profile_requirement_edges(
            {"required": required, "owner": owner},
            {"required", "owner"}, {"required", "owner"}, "skyrimse", LOGGER,
            enabled_plugin_names={"patch.esp", "core.esm"},
        )
        self.assertEqual([(edge["requiredModRef"], edge["requiringModRef"]) for edge in edges],
                         [("required", "owner")])
        self.assertEqual(report["counts"]["plugin_master.resolved"], 1)

    def test_missing_nexus_targets_and_external_requirements_are_info_not_warnings(self):
        import io

        duplicate_a = _record("Variant A", nexus_mod=101)
        duplicate_b = _record("Variant B", nexus_mod=101)
        owner = _record("Patch", page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [
                {"gameId": "1", "modId": "999", "modName": "Not Installed",
                 "externalRequirement": False},
                {"gameId": "1", "modId": "888", "modName": "SKSE",
                 "externalRequirement": True},
                {"gameId": "1", "modId": "101", "modName": "Ambiguous Page",
                 "externalRequirement": False},
            ],
        })
        stream = io.StringIO()
        logger = logging.getLogger("test.common-requirement-severity")
        logger.handlers.clear()
        logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(levelname)s:%(message)s"))
        logger.addHandler(handler)
        try:
            edges, report = resolve_profile_requirement_edges(
                {"a": duplicate_a, "b": duplicate_b, "owner": owner},
                {"a", "b", "owner"}, {"a", "b", "owner"}, "skyrimse", logger,
            )
        finally:
            logger.removeHandler(handler)

        self.assertEqual(edges, [])
        output = stream.getvalue()
        self.assertIn("INFO:Requirement resolver: source=nexus_mod_page status=unresolved", output)
        self.assertIn("reason=external_requirement", output)
        self.assertIn("WARNING:Requirement resolver: source=nexus_mod_page status=unresolved", output)
        self.assertIn("reason=ambiguous_active_target", output)
        self.assertEqual(report["counts"]["nexus_mod_page.unresolved"], 3)

    def test_inactive_optional_patch_does_not_report_its_missing_master(self):
        import io

        mods = {
            "base": _record("Base Mod", plugin_files=["Data/Core.esm"]),
            "owner": _record(
                "Optional Patch Package",
                plugin_files=["Data/OptionalPatch.esp"],
                plugin_masters=[{
                    "pluginFile": "Data/OptionalPatch.esp",
                    "masters": ["MissingOptionalMaster.esm"],
                }],
            ),
        }
        stream = io.StringIO()
        logger = logging.getLogger("test.inactive-optional-plugin")
        logger.handlers.clear()
        logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(levelname)s:%(message)s"))
        logger.addHandler(handler)
        try:
            edges, report = resolve_profile_requirement_edges(
                mods, set(mods), set(mods), "skyrimse", logger,
                enabled_plugin_names={"Core.esm"},
            )
        finally:
            logger.removeHandler(handler)

        self.assertEqual(edges, [])
        self.assertEqual(report["counts"]["plugin_master.ignored"], 1)
        self.assertEqual(report["counts"]["skip.plugin_not_active"], 1)
        self.assertNotIn("MissingOptionalMaster.esm", stream.getvalue())
        self.assertNotIn("WARNING:Requirement resolver", stream.getvalue())

    def test_active_plugin_with_missing_master_remains_a_warning(self):
        import io

        mods = {
            "owner": _record(
                "Active Patch Package",
                plugin_files=["Data/ActivePatch.esp"],
                plugin_masters=[{
                    "pluginFile": "Data/ActivePatch.esp",
                    "masters": ["MissingRequiredMaster.esm"],
                }],
            ),
        }
        stream = io.StringIO()
        logger = logging.getLogger("test.active-plugin-missing-master")
        logger.handlers.clear()
        logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(levelname)s:%(message)s"))
        logger.addHandler(handler)
        try:
            edges, report = resolve_profile_requirement_edges(
                mods, set(mods), set(mods), "skyrimse", logger,
                enabled_plugin_names={"ActivePatch.esp"},
            )
        finally:
            logger.removeHandler(handler)

        self.assertEqual(edges, [])
        self.assertEqual(report["counts"]["plugin_master.unresolved"], 1)
        self.assertIn("WARNING:Requirement resolver: source=plugin_master", stream.getvalue())
        self.assertIn("MissingRequiredMaster.esm", stream.getvalue())

    def test_skyrim_creation_club_masters_are_implicitly_game_content(self):
        mods = {
            "owner": _record(
                "USSEP",
                plugin_files=["Unofficial Patch.esp"],
                plugin_masters=[{
                    "pluginFile": "Unofficial Patch.esp",
                    "masters": [
                        "ccbgssse001-fish.esm",
                        "ccqdrsse001-survivalmode.esl",
                        "ccbgssse037-curios.esl",
                        "_ResourcePack.esl",
                    ],
                }],
            ),
        }
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
            enabled_plugin_names={"Unofficial Patch.esp"},
        )
        self.assertEqual(edges, [])
        self.assertEqual(report["counts"]["plugin_master.ignored"], 4)
        self.assertEqual(report["counts"].get("plugin_master.unresolved", 0), 0)
        self.assertEqual(report["counts"]["skip.game_master"], 4)

    def test_creation_club_game_master_is_ignored_when_reported_by_profile(self):
        mods = {
            "owner": _record(
                "USSEP",
                plugin_files=["Unofficial Patch.esp"],
                plugin_masters=[{
                    "pluginFile": "Unofficial Patch.esp",
                    "masters": ["ccbgssse001-fish.esm"],
                }],
            ),
        }
        edges, report = resolve_profile_requirement_edges(
            mods, set(mods), set(mods), "skyrimse", LOGGER,
            enabled_plugin_names={"Unofficial Patch.esp"},
            game_master_names={"ccbgssse001-fish.esm"},
        )
        self.assertEqual(edges, [])
        self.assertEqual(report["counts"]["plugin_master.ignored"], 1)
        self.assertEqual(report["counts"]["skip.game_master"], 1)

    def test_common_edges_are_used_by_mo2_priority_graph(self):
        required = _record("Core", nexus_mod=101, version=None)
        owner = _record("Patch", nexus_mod=202, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "101", "modName": "Core",
                "externalRequirement": False,
            }],
        })
        ordered, stats = vortex_rules_to_mo2_order(
            [{"modRef": "owner", "targetName": "MO2 Patch"},
             {"modRef": "required", "targetName": "MO2 Core"}],
            {"required": required, "owner": owner}, LOGGER,
            active_profile_refs={"required", "owner"}, game_id="skyrimse",
        )
        self.assertEqual([item["modRef"] for item in ordered], ["required", "owner"])
        self.assertEqual(stats["nexusModPageRequirementEdges"], 1)
        reason = next(item for item in stats["priorityOrderReasons"] if item["targetMod"] == "MO2 Patch")
        self.assertEqual(reason["predecessors"][0]["reason"], "nexus_mod_page")

    def test_native_vortex_requires_is_passed_back_to_disambiguate_same_owner_page_requirement(self):
        core = _record("HIMBO Core", nexus_mod=46311, nexus_file=728971)
        refits = _record("HIMBO Refits", nexus_mod=46311, nexus_file=731729)
        owner = _record("BnP Male Skin", nexus_mod=65402, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "46311", "modName": "HIMBO",
                "externalRequirement": False,
            }],
        })
        owner["extensions"]["vortex"]["modRules"] = [{
            "type": "requires", "reference": {
                "id": "refits", "customFileName": "HIMBO Refits",
            },
        }]
        mods = {"core": core, "refits": refits, "owner": owner}
        matched = [
            {"modRef": "owner", "targetName": "MO2 BnP Male Skin"},
            {"modRef": "core", "targetName": "MO2 HIMBO Core"},
            {"modRef": "refits", "targetName": "MO2 HIMBO Refits"},
        ]
        ordered, stats = vortex_rules_to_mo2_order(
            matched, mods, LOGGER, active_profile_refs=set(mods),
            game_id="skyrimse",
        )
        self.assertLess(
            [item["modRef"] for item in ordered].index("refits"),
            [item["modRef"] for item in ordered].index("owner"),
        )
        self.assertEqual(stats["nexusModPageRequirementEdges"], 1)
        page_report = next(item for item in stats["commonRequirementResolution"]["records"]
                           if item["source"] == "nexus_mod_page")
        self.assertEqual(page_report["status"], "resolved")
        self.assertEqual(page_report["candidateModRefs"], ["refits"])
        self.assertEqual(page_report["resolutionMethod"], "same_owner_dependency_corroboration")
        self.assertEqual(page_report["corroboratingEvidence"][0]["source"], "vortex_requires")

    def test_unresolved_native_requires_rule_is_explained_for_ambiguous_page_requirement(self):
        core = _record("HIMBO Core", nexus_mod=46311, nexus_file=728971)
        refits = _record("HIMBO Refits", nexus_mod=46311, nexus_file=731729)
        owner = _record("BnP Male Skin", nexus_mod=65402, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "46311", "modName": "HIMBO",
                "externalRequirement": False,
            }],
        })
        owner["extensions"]["vortex"]["modRules"] = [{
            "type": "requires", "reference": {
                "id": "missing-himbo-key", "customFileName": "Missing HIMBO reference",
            },
        }]
        mods = {"core": core, "refits": refits, "owner": owner}
        matched = [
            {"modRef": "owner", "targetName": "MO2 BnP Male Skin"},
            {"modRef": "core", "targetName": "MO2 HIMBO Core"},
            {"modRef": "refits", "targetName": "MO2 HIMBO Refits"},
        ]
        _ordered, stats = vortex_rules_to_mo2_order(
            matched, mods, LOGGER, active_profile_refs=set(mods), game_id="skyrimse",
        )
        page_report = next(item for item in stats["commonRequirementResolution"]["records"]
                           if item["source"] == "nexus_mod_page")
        diag = page_report["corroborationDiagnostics"]
        self.assertEqual(page_report["status"], "unresolved")
        self.assertEqual(diag["status"], "owner_rules_present_but_unresolved")
        self.assertEqual(diag["ownerUnresolvedRuleCount"], 1)
        native_rule = next(item for item in diag["ownerRuleDiagnostics"]
                           if item["source"] == "vortex_requires")
        self.assertIn("Missing HIMBO reference", native_rule["identity"])

    def test_skyrimvr_file_domain_is_accepted_but_profile_variant_remains_vr(self):
        mods = {
            "target": _record("Core VR", game="skyrimvr", nexus_mod=101, nexus_file=501, file_version_id=9001),
            "owner": _record("Patch VR", game="skyrimvr", nexus_mod=202, nexus_file=601, file_version_id=9002, file_requirements={
                "status": "fetched", "gameDomain": "skyrimspecialedition", "nexusFileId": "601",
                "materializedRanges": {"dependencies": [{
                    "definition_id": "def-vr", "mod_id": "101", "version_id": "9001", "mod_file_id": "55",
                }]},
            }),
            "se-target": _record("Core SE", game="skyrimse", nexus_mod=101, nexus_file=502),
        }
        edges, _report = resolve_profile_requirement_edges(
            mods, {"target", "owner"}, {"target", "owner"}, "skyrimvr", LOGGER,
        )
        self.assertEqual([(e["requiredModRef"], e["requiringModRef"]) for e in edges],
                         [("target", "owner")])


    def test_explicit_companion_recommendation_resolves_as_recommends(self):
        target = _record("Core", nexus_mod=101, vortex_key="vortex-core-key")
        owner = _record("Patch", nexus_mod=202, dependencies_known=True, dependencies=[{
            "modRef": "vortex-core-key", "targetReferenceField": "vortexModKey",
            "targetReferenceValue": "vortex-core-key", "targetVortexModKey": "vortex-core-key",
            "type": "recommended",
        }])
        edges, report = resolve_profile_requirement_edges(
            {"core": target, "patch": owner}, {"core", "patch"}, {"core", "patch"},
            "skyrimse", LOGGER,
        )
        companion_edges = [edge for edge in edges if edge["source"] == "companion_dependency_metadata"]
        self.assertEqual(len(companion_edges), 1)
        self.assertEqual(companion_edges[0]["relationshipType"], "recommends")
        self.assertEqual((companion_edges[0]["requiredModRef"], companion_edges[0]["requiringModRef"]),
                         ("core", "patch"))
        self.assertEqual(report["counts"]["companion_dependency_metadata.resolved"], 1)

    def test_explicit_companion_dependency_resolves_by_exact_vortex_key(self):
        target = _record("Core", nexus_mod=101, vortex_key="vortex-core-key")
        owner = _record("Patch", nexus_mod=202, dependencies_known=True, dependencies=[{
            "modRef": "vortex-core-key", "targetReferenceField": "vortexModKey",
            "targetReferenceValue": "vortex-core-key", "targetVortexModKey": "vortex-core-key",
            "type": "required",
        }])
        edges, report = resolve_profile_requirement_edges(
            {"core": target, "patch": owner}, {"core", "patch"}, {"core", "patch"},
            "skyrimse", LOGGER,
        )
        companion_edges = [edge for edge in edges if edge["source"] == "companion_dependency_metadata"]
        self.assertEqual([(edge["requiredModRef"], edge["requiringModRef"]) for edge in companion_edges],
                         [("core", "patch")])
        self.assertEqual(report["counts"]["companion_dependency_metadata.resolved"], 1)

    def test_explicit_companion_dependency_resolves_by_exact_file_id_and_checks_mod_id(self):
        target = _record("Core", nexus_mod=101, nexus_file=501)
        wrong_page = _record("Wrong package", nexus_mod=999, nexus_file=502)
        owner = _record("Patch", nexus_mod=202, dependencies_known=True, dependencies=[{
            "modRef": "501", "targetReferenceField": "fileId", "targetReferenceValue": "501",
            "targetFileId": "501", "targetModId": "101", "type": "required",
        }])
        edges, _report = resolve_profile_requirement_edges(
            {"core": target, "wrong": wrong_page, "patch": owner},
            {"core", "wrong", "patch"}, {"core", "wrong", "patch"}, "skyrimse", LOGGER,
        )
        companion_edges = [edge for edge in edges if edge["source"] == "companion_dependency_metadata"]
        self.assertEqual([(edge["requiredModRef"], edge["requiringModRef"]) for edge in companion_edges],
                         [("core", "patch")])

    def test_companion_dependency_mod_id_alone_does_not_guess_between_file_variants(self):
        main = _record("Core Main", nexus_mod=101, nexus_file=501)
        optional = _record("Core Optional", nexus_mod=101, nexus_file=502)
        owner = _record("Patch", nexus_mod=202, dependencies_known=True, dependencies=[{
            "modRef": "101", "targetReferenceField": "modId", "targetReferenceValue": "101",
            "targetModId": "101", "type": "required",
        }])
        edges, report = resolve_profile_requirement_edges(
            {"main": main, "optional": optional, "patch": owner},
            {"main", "optional", "patch"}, {"main", "optional", "patch"}, "skyrimse", LOGGER,
        )
        self.assertFalse(any(edge["source"] == "companion_dependency_metadata" for edge in edges))
        unresolved = next(item for item in report["records"]
                          if item["source"] == "companion_dependency_metadata")
        self.assertEqual(unresolved["reason"], "ambiguous_active_target")
        self.assertEqual(set(unresolved["candidateModRefs"]), {"main", "optional"})

    def test_companion_nexus_mod_id_does_not_union_coincidentally_equal_vortex_key(self):
        target = _record("Core Mod Page", nexus_mod=101, nexus_file=501)
        coincidental_key = _record("Unrelated Mod With Numeric Storage Key", nexus_mod=202,
                                   nexus_file=502, vortex_key="101")
        owner = _record("Patch", nexus_mod=303, dependencies_known=True, dependencies=[{
            "modRef": "101", "targetReferenceField": "modId", "targetReferenceValue": "101",
            "targetModId": "101", "type": "required",
        }])
        edges, report = resolve_profile_requirement_edges(
            {"target": target, "decoy": coincidental_key, "patch": owner},
            {"target", "decoy", "patch"}, {"target", "decoy", "patch"}, "skyrimse", LOGGER,
        )
        companion_edges = [edge for edge in edges if edge["source"] == "companion_dependency_metadata"]
        self.assertEqual([(edge["requiredModRef"], edge["requiringModRef"]) for edge in companion_edges],
                         [("target", "patch")])
        resolved = next(item for item in report["records"]
                        if item["source"] == "companion_dependency_metadata")
        self.assertEqual(resolved["candidateModRefs"], ["target"])

    def test_companion_dependency_does_not_reinterpret_mismatched_file_id_as_mod_id(self):
        target = _record("Core", nexus_mod=101, nexus_file=501)
        owner = _record("Patch", nexus_mod=202, dependencies_known=True, dependencies=[{
            "modRef": "999", "targetReferenceField": "fileId", "targetReferenceValue": "999",
            "targetFileId": "999", "targetModId": "101", "type": "required",
        }])
        edges, report = resolve_profile_requirement_edges(
            {"core": target, "patch": owner}, {"core", "patch"}, {"core", "patch"},
            "skyrimse", LOGGER,
        )
        self.assertFalse(any(edge["source"] == "companion_dependency_metadata" for edge in edges))
        unresolved = next(item for item in report["records"]
                          if item["source"] == "companion_dependency_metadata")
        self.assertEqual(unresolved["reason"], "target_not_active_or_not_found")

    def test_companion_dependency_notes_with_conditional_language_are_not_hard_rules(self):
        target = _record("Core", nexus_mod=101, nexus_file=501)
        owner = _record("Patch", nexus_mod=202, dependencies_known=True, dependencies=[{
            "modRef": "core", "targetReferenceField": "modRef", "targetReferenceValue": "core",
            "type": "required", "notes": "Only required when using the optional patch",
        }])
        edges, report = resolve_profile_requirement_edges(
            {"core": target, "patch": owner}, {"core", "patch"}, {"core", "patch"},
            "skyrimse", LOGGER,
        )
        self.assertFalse(any(edge["source"] == "companion_dependency_metadata" for edge in edges))
        ignored = next(item for item in report["records"]
                       if item["source"] == "companion_dependency_metadata")
        self.assertEqual(ignored["status"], "ignored")
        self.assertEqual(ignored["reason"], "optional_or_conditional_notes_require_review")

    def test_nexus_page_dependency_notes_with_conditional_language_are_not_hard_rules(self):
        target = _record("Core", nexus_mod=101)
        owner = _record("Patch", nexus_mod=202, page={
            "status": "fetched", "gameId": "1", "nexusRequirements": [{
                "gameId": "1", "modId": "101", "modName": "Core",
                "notes": "Only required if you use the compatibility patch",
            }],
        })
        edges, report = resolve_profile_requirement_edges(
            {"core": target, "patch": owner}, {"core", "patch"}, {"core", "patch"},
            "skyrimse", LOGGER,
        )
        self.assertFalse(any(edge["source"] == "nexus_mod_page" for edge in edges))
        ignored = next(item for item in report["records"] if item["source"] == "nexus_mod_page")
        self.assertEqual(ignored["status"], "ignored")
        self.assertEqual(ignored["reason"], "optional_or_conditional_notes_require_review")

    def test_companion_dependency_with_empty_condition_list_is_unconditional(self):
        target = _record("Core", nexus_mod=101, nexus_file=501)
        owner = _record("Patch", nexus_mod=202, dependencies_known=True, dependencies=[{
            "modRef": "core", "targetReferenceField": "modRef", "targetReferenceValue": "core",
            "type": "required", "condition": [], "versionRange": [],
        }])
        edges, report = resolve_profile_requirement_edges(
            {"core": target, "patch": owner}, {"core", "patch"}, {"core", "patch"},
            "skyrimse", LOGGER,
        )
        companion_edges = [edge for edge in edges if edge["source"] == "companion_dependency_metadata"]
        self.assertEqual([(edge["requiredModRef"], edge["requiringModRef"]) for edge in companion_edges],
                         [("core", "patch")])
        self.assertEqual(report["counts"]["companion_dependency_metadata.resolved"], 1)

    def test_companion_dependency_skips_optional_conditional_and_versioned_entries(self):
        target = _record("Core", nexus_mod=101, nexus_file=501)
        owner = _record("Patch", nexus_mod=202, dependencies_known=True, dependencies=[
            {"modRef": "core", "targetReferenceField": "modRef", "targetReferenceValue": "core", "type": "optional"},
            {"modRef": "core", "targetReferenceField": "modRef", "targetReferenceValue": "core", "type": "required", "condition": {"game": "skyrimse"}},
            {"modRef": "core", "targetReferenceField": "modRef", "targetReferenceValue": "core", "type": "required", "versionRange": {"min": "2.0"}},
        ])
        edges, report = resolve_profile_requirement_edges(
            {"core": target, "patch": owner}, {"core", "patch"}, {"core", "patch"},
            "skyrimse", LOGGER,
        )
        self.assertFalse(any(edge["source"] == "companion_dependency_metadata" for edge in edges))
        ignored = [item for item in report["records"] if item["source"] == "companion_dependency_metadata"]
        self.assertEqual(len(ignored), 3)
        self.assertTrue(all(item["status"] == "ignored" for item in ignored))

    def test_companion_dependency_file_groups_are_not_flattened_into_native_requires(self):
        target = _record("Core", nexus_mod=101, nexus_file=501)
        owner = _record("Patch", nexus_mod=202, dependencies_known=True, dependencies=[{
            "modRef": "501", "targetReferenceField": "fileId", "targetReferenceValue": "501",
            "targetFileId": "501", "type": "required", "sourceField": "fileDependencies",
        }])
        edges, report = resolve_profile_requirement_edges(
            {"core": target, "patch": owner}, {"core", "patch"}, {"core", "patch"},
            "skyrimse", LOGGER,
        )
        self.assertFalse(any(edge["source"] == "companion_dependency_metadata" for edge in edges))
        ignored = next(item for item in report["records"]
                       if item["source"] == "companion_dependency_metadata")
        self.assertEqual(ignored["status"], "ignored")
        self.assertEqual(ignored["reason"], "grouped_file_dependency_metadata_requires_group_aware_resolution")

    def test_companion_dependency_legacy_reference_only_matches_exact_source_ref_or_key(self):
        target = _record("Core", nexus_mod=101, vortex_key="old-vortex-key")
        owner = _record("Patch", nexus_mod=202, dependencies_known=True, dependencies=[{
            "modRef": "old-vortex-key", "type": "required",
        }])
        edges, _report = resolve_profile_requirement_edges(
            {"core-ref": target, "patch": owner}, {"core-ref", "patch"}, {"core-ref", "patch"},
            "skyrimse", LOGGER,
        )
        companion_edges = [edge for edge in edges if edge["source"] == "companion_dependency_metadata"]
        self.assertEqual([(edge["requiredModRef"], edge["requiringModRef"]) for edge in companion_edges],
                         [("core-ref", "patch")])



if __name__ == "__main__":
    unittest.main()
