# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import json
import logging
from io import StringIO
from pathlib import Path
import tempfile
import zipfile
import unittest
from unittest.mock import patch

from mo2_vortex_bridge import companion
from mo2_vortex_bridge.collection_transfer import _find_related_mod_record
from mo2_vortex_bridge.companion import vortex_export_to_manifest
from mo2_vortex_bridge import vortex_files
from mo2_vortex_bridge.selection import (
    apply_manifest_selection, source_manifest_is_trusted_active_only,
)


LOGGER = logging.getLogger("test.active-only-data-scan")
LOGGER.addHandler(logging.NullHandler())


class ActiveOnlyDataScanTests(unittest.TestCase):
    def test_mo2_reads_dependencies_and_fomod_only_for_active_profile_mods(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            profile_dir = root / "profiles" / "Source"
            mods_dir.mkdir()
            profile_dir.mkdir(parents=True)
            for name in ("(Body) Active Mod", "(Body) Disabled Mod", "(Ostim addon) Unlisted Mod"):
                folder = mods_dir / name
                folder.mkdir()
                (folder / "meta.ini").write_text(
                    "[General]\nversion=1.0\n\n[Bridge Metadata]\n"
                    'dependenciesJson=[{"modId":123,"fileId":456,"version":"1.0"}]\n'
                    "dependenciesKnown=true\n", encoding="utf-8"
                )
            (profile_dir / "modlist.txt").write_text(
                "+(Body) Active Mod\n-(Body) Disabled Mod\n", encoding="utf-8"
            )

            fomod_seen = []
            dependency_seen = []
            original_fomod = companion._mo2_fomod_from_ini
            original_dependency = companion._convert_dependency

            def track_fomod(ini, logger, mod_name):
                fomod_seen.append(mod_name)
                return original_fomod(ini, logger, mod_name)

            def track_dependency(value):
                dependency_seen.append(value)
                return original_dependency(value)

            with patch.object(companion, "_mo2_fomod_from_ini", side_effect=track_fomod), \
                 patch.object(companion, "_convert_dependency", side_effect=track_dependency):
                result = companion.export_mo2(
                    mods_dir, profile_dir, "skyrimspecialedition", "Source", None, None,
                    root / "source.mvtb", LOGGER,
                    selection={"loot_userlist": False, "save_games": False, "game_settings": False},
                )

            self.assertEqual(fomod_seen, ["(Body) Active Mod"])
            self.assertEqual(len(dependency_seen), 1)
            self.assertEqual(result["selectedModRecordCount"], 1)
            self.assertEqual(result["activeOnlyStats"]["sourceInstalledModRecords"], 3)
            with zipfile.ZipFile(root / "source.mvtb", "r") as bundle:
                exported_manifest = json.loads(bundle.read("manifest.json").decode("utf-8"))
            self.assertEqual(exported_manifest["mods"][0]["name"], "(Body) Active Mod")
            self.assertEqual(
                exported_manifest["mods"][0]["extensions"]["mo2"]["sourceFolderName"],
                "(Body) Active Mod",
            )

    def test_dependency_selection_removes_dependency_payload_and_provenance(self):
        manifest = {
            "source": {"manager": "vortex"},
            "mods": [{
                "id": "active", "name": "Active",
                "dependencies": [{"modId": 1}],
                "extensions": {"vortex": {
                    "dependenciesKnown": True,
                    "dependenciesSourceField": "persistent.mods.dependencies",
                    "modAttributes": {"dependencies": [{"modId": 1}]},
                }},
            }],
            "profiles": [{"id": "source", "mods": [{"modRef": "active", "enabled": True}]}],
        }
        filtered = apply_manifest_selection(
            manifest, {"dependencies": False}, LOGGER
        )
        record = filtered["mods"][0]
        self.assertEqual(record["dependencies"], [])
        self.assertNotIn("dependenciesKnown", record["extensions"]["vortex"])
        self.assertNotIn("dependenciesSourceField", record["extensions"]["vortex"])
        self.assertNotIn("dependencies", record["extensions"]["vortex"]["modAttributes"])

    def test_vortex_reads_fomod_and_dependencies_only_for_active_internal_mod_ids(self):
        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "active-internal-id": {"archiveId": "active-download", "attributes": {"customFileName": "Active Mod"}},
                    "disabled-internal-id": {"archiveId": "disabled-download", "attributes": {"customFileName": "Disabled Mod"}},
                }},
                "downloads": {"files": {
                    "active-download": {"modInfo": {"meta": {"installerChoices": {"active": True}}}},
                    "disabled-download": {"modInfo": {"meta": {"installerChoices": {"disabled": True}}}},
                }},
                "profiles": {"profile-id": {
                    "name": "Active Profile", "gameId": "skyrimse",
                    "modState": {
                        "active-internal-id": {"enabled": True},
                        "disabled-internal-id": {"enabled": False},
                    },
                }},
            },
            "settings": {"gameMode": {"current": "skyrimse"},
                         "profiles": {"activeProfileId": "profile-id"}},
        }
        fomod_seen = []
        dependency_seen = []
        original_fomod = vortex_files._find_installer_choices
        original_dependency = vortex_files._dependencies

        def track_fomod(mod):
            fomod_seen.append(mod.get("attributes", {}).get("customFileName"))
            return original_fomod(mod)

        def track_dependency(objects):
            dependency_seen.append(objects[0].get("attributes", {}).get("customFileName"))
            return original_dependency(objects)

        with patch.object(vortex_files, "_find_installer_choices", side_effect=track_fomod), \
             patch.object(vortex_files, "_dependencies", side_effect=track_dependency):
            exported = vortex_files.vortex_state_to_export(
                state, LOGGER, "skyrimse", "profile-id", None,
                include_fomod=True, include_dependencies=True,
            )

        self.assertEqual([mod["id"] for mod in exported["mods"]], ["active-internal-id"])
        self.assertEqual(fomod_seen, ["Active Mod"])
        self.assertEqual(dependency_seen, ["Active Mod"])


    def test_vortex_keeps_all_native_relationships_but_skips_order_rules_when_rule_transfer_is_disabled(self):
        native_rules = [
            {"type": "requires", "reference": {"id": "required-id"}},
            {"type": "incompatible", "reference": {"id": "incompatible-id"}},
            {"type": "recommends", "reference": {"id": "recommended-id"}},
            {"type": "provides", "reference": {"id": "provides-id"}},
        ]
        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "active-id": {
                        "attributes": {"customFileName": "Active Mod", "rules": [
                            {"type": "after", "reference": {"id": "after-id"}},
                            *native_rules,
                        ]},
                        "rules": [{"type": "before", "reference": {"id": "before-id"}}],
                    },
                }},
                "profiles": {"profile-id": {
                    "name": "Active Profile", "gameId": "skyrimse",
                    "modState": {"active-id": {"enabled": True}},
                    "rules": [{"type": "after", "reference": {"id": "target"}}],
                }},
            },
            "settings": {"gameMode": {"current": "skyrimse"},
                         "profiles": {"activeProfileId": "profile-id"}},
        }
        exported = vortex_files.vortex_state_to_export(
            state, LOGGER, "skyrimse", "profile-id", None,
            include_fomod=False, include_dependencies=False, include_mod_rules=False,
        )
        self.assertEqual(exported["profileRules"], [])
        self.assertEqual(exported["mods"][0]["modRules"], native_rules)

    def test_both_import_directions_only_trust_none_status_with_active_only_provenance(self):
        untrusted = {"extensions": {}}
        trusted_desktop_export = {"extensions": {"desktopGui": {"activeOnly": True}}}
        trusted_profile_export = {"extensions": {}, "profiles": [{
            "extensions": {"transferBridge": {"sourceProfileActiveOnly": True}}
        }]}
        self.assertFalse(source_manifest_is_trusted_active_only(untrusted))
        self.assertTrue(source_manifest_is_trusted_active_only(trusted_desktop_export))
        self.assertTrue(source_manifest_is_trusted_active_only(trusted_profile_export))

        # An explicitly disabled member is never admitted, even when the
        # producer proves that the rest of the package was pre-filtered.
        self.assertFalse(source_manifest_is_trusted_active_only(untrusted, {"mods": []}))
        self.assertTrue(source_manifest_is_trusted_active_only(trusted_desktop_export, {"mods": []}))

    def test_vortex_active_only_provenance_survives_when_status_copy_is_unchecked(self):
        manifest, _ = vortex_export_to_manifest({
            "format": companion.EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {"id": "active-profile", "name": "Active Profile"},
            "activeOnly": True,
            "transferSelection": {"mod_status": False, "profile_membership": True},
            "mods": [
                {"id": "active-id", "name": "Active", "enabled": None},
                {"id": "disabled-id", "name": "Disabled", "enabled": False},
            ],
        }, None, LOGGER)
        profile = manifest["profiles"][0]
        self.assertEqual([entry["modRef"] for entry in profile["mods"]], ["vortex-active-id"])
        self.assertIsNone(profile["mods"][0]["enabled"])
        self.assertTrue(source_manifest_is_trusted_active_only(manifest, profile))

    def test_vortex_category_id_without_name_or_path_is_ignored_without_warning(self):
        manifest, _members = vortex_export_to_manifest({
            "format": companion.EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {"id": "active-profile", "name": "Active Profile"},
            "activeOnly": True,
            "mods": [{
                "id": "skyui-key",
                "name": "(UI Mods) SkyUI_SE",
                "enabled": True,
                "version": "6.12",
                "categoryId": "26",
                "categoryIds": ["26"],
                "categoryName": None,
                "categoryPath": [],
                "categoryRecords": [],
                "unresolvedCategoryIds": ["26"],
                "categoryCatalogKeys": ["skyrimse"],
            }],
        }, None, LOGGER)

        mod_record = manifest["mods"][0]
        self.assertEqual(mod_record["categories"], [])

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            target = mods_dir / "(UI Mods) SkyUI_SE"
            target.mkdir(parents=True)
            (target / "meta.ini").write_text(
                "[General]\nname=(UI Mods) SkyUI_SE\ncategory=7\n",
                encoding="utf-8",
            )

            capture_logger = logging.getLogger("test.vortex-category-id-only")
            capture_logger.setLevel(logging.DEBUG)
            capture_logger.propagate = False
            stream = StringIO()
            handler = logging.StreamHandler(stream)
            capture_logger.addHandler(handler)
            try:
                companion.apply_to_mo2(
                    root / "unused.mvtb", mods_dir, None, False, True, True, capture_logger,
                    bundle_data=(manifest, {}),
                    precomputed_target_by_mod_ref={mod_record["id"]: target},
                )
            finally:
                capture_logger.removeHandler(handler)
                handler.close()

            applied_log = stream.getvalue()
            self.assertNotIn("Could not map source category", applied_log)
            self.assertNotIn("Could not map some source categories", applied_log)
            meta_text = (target / "meta.ini").read_text(encoding="utf-8")
            self.assertIn("category=7", meta_text)
            self.assertNotIn("nexusCategory=26", meta_text)

    def test_collection_reference_id_hint_is_not_used_as_mod_name_fallback(self):
        state = {
            "persistent": {"mods": {"skyrimse": {
                "internal-mod-key": {"attributes": {
                    "customFileName": "Known Mod", "modName": "Known Mod",
                    "fileName": "KnownMod-123-1.0.7z",
                }}
            }}}
        }
        # idHint is descriptive Vortex reference data only. It must not invent
        # a source-mod match when native archive/file identifiers are absent.
        mod_key, record = _find_related_mod_record(
            state, "skyrimse", {"idHint": "Known Mod"}
        )
        self.assertIsNone(mod_key)
        self.assertEqual(record, {})

        # A concrete archive ID remains a valid native source relationship.
        state["persistent"]["downloads"] = {"files": {}}
        state["persistent"]["mods"]["skyrimse"]["internal-mod-key"]["archiveId"] = "archive-1"
        mod_key, record = _find_related_mod_record(
            state, "skyrimse", {"archiveId": "archive-1", "idHint": "Different Hint"}
        )
        self.assertEqual(mod_key, "internal-mod-key")
        self.assertIn("attributes", record)

    def test_vortex_category_catalog_falls_back_to_same_games_nexus_domain_key(self):
        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "active-id": {"attributes": {"customFileName": "Body Mod", "categoryId": "26"}},
                }},
                "profiles": {"profile-id": {
                    "name": "Active Profile", "gameId": "skyrimse",
                    "modState": {"active-id": {"enabled": True}},
                }},
                # Legacy/domain-keyed catalogue for the same canonical game.
                "categories": {"skyrimspecialedition": {
                    "26": {"name": "Body", "order": 0},
                    "10": {"name": "Appearance", "order": 1},
                }},
            },
            "settings": {"gameMode": {"current": "skyrimse"},
                         "profiles": {"activeProfileId": "profile-id"}},
        }
        exported = vortex_files.vortex_state_to_export(
            state, LOGGER, "skyrimse", "profile-id", None,
            include_fomod=False, include_dependencies=False, include_mod_rules=False,
        )
        mod = exported["mods"][0]
        self.assertEqual(mod["categoryRecords"][0]["name"], "Body")
        self.assertEqual([item["name"] for item in mod["categoryRecords"][0]["path"]], ["Body"])
        self.assertEqual(mod["categoryCatalogKeys"], ["skyrimspecialedition"])
        self.assertEqual(mod["unresolvedCategoryIds"], [])

        # The resolved source hierarchy must survive bundle conversion and be
        # materialized as a target-local MO2 category, not by copying Vortex ID 26.
        manifest, _members = vortex_export_to_manifest({
            "format": companion.EXPORT_FORMAT,
            "game": {"id": "skyrimse", "name": "Skyrim Special Edition"},
            "profile": {"id": "profile-id", "name": "Active Profile"},
            "activeOnly": True,
            "mods": exported["mods"],
        }, None, LOGGER)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            target = mods_dir / "Body Mod"
            target.mkdir(parents=True)
            (target / "meta.ini").write_text("[General]\nname=Body Mod\n", encoding="utf-8")
            result = companion.apply_to_mo2(
                root / "unused.mvtb", mods_dir, None, False, True, True, LOGGER,
                bundle_data=(manifest, {}),
                precomputed_target_by_mod_ref={"vortex-active-id": target},
            )
            self.assertEqual(result["categories"]["created"], 1)
            self.assertIn("Body", (root / "categories.dat").read_text(encoding="utf-8"))
            self.assertRegex((target / "meta.ini").read_text(encoding="utf-8"), r"(?m)^category=(?!26$)\d+$")

    def test_vortex_inline_category_name_is_used_when_category_catalog_is_missing(self):
        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "active-id": {"attributes": {
                        "customFileName": "UI Mod", "categoryId": "82", "categoryName": "UI Mods",
                    }},
                }},
                "profiles": {"profile-id": {
                    "name": "Active Profile", "gameId": "skyrimse",
                    "modState": {"active-id": {"enabled": True}},
                }},
                "categories": {},
            },
            "settings": {"gameMode": {"current": "skyrimse"},
                         "profiles": {"activeProfileId": "profile-id"}},
        }
        exported = vortex_files.vortex_state_to_export(
            state, LOGGER, "skyrimse", "profile-id", None,
            include_fomod=False, include_dependencies=False, include_mod_rules=False,
        )
        mod = exported["mods"][0]
        self.assertEqual(mod["categoryRecords"][0]["name"], "UI Mods")
        self.assertEqual(mod["categoryRecords"][0]["source"], "vortex-mod-inline")
        self.assertEqual(mod["unresolvedCategoryIds"], [])


    def test_vortex_category_catalog_normalizes_wrapped_list_shapes(self):
        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "active-id": {"attributes": {"customFileName": "Body Mod", "categoryId": "26"}},
                }},
                "profiles": {"profile-id": {
                    "name": "Active Profile", "gameId": "skyrimse",
                    "modState": {"active-id": {"enabled": True}},
                }},
                "categories": {"skyrimse": {"data": {"categories": [
                    {"id": 4, "name": "Appearance", "order": 0},
                    {"id": 26, "label": "Body", "parentCategory": 4, "order": 1},
                ]}}},
            },
            "settings": {"gameMode": {"current": "skyrimse"},
                         "profiles": {"activeProfileId": "profile-id"}},
        }
        exported = vortex_files.vortex_state_to_export(
            state, LOGGER, "skyrimse", "profile-id", None,
            include_fomod=False, include_dependencies=False, include_mod_rules=False,
        )
        mod = exported["mods"][0]
        self.assertEqual(mod["categoryRecords"][0]["name"], "Body")
        self.assertEqual([item["name"] for item in mod["categoryRecords"][0]["path"]],
                         ["Appearance", "Body"])
        self.assertEqual(mod["unresolvedCategoryIds"], [])

    def test_vortex_inline_category_object_and_parent_are_resolved(self):
        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "active-id": {"attributes": {"customFileName": "Body Mod", "category": {
                        "id": "26", "name": "Body", "parentCategory": {
                            "id": "4", "name": "Appearance",
                        },
                    }}},
                }},
                "profiles": {"profile-id": {
                    "name": "Active Profile", "gameId": "skyrimse",
                    "modState": {"active-id": {"enabled": True}},
                }},
                "categories": {"skyrimse": {}},
            },
            "settings": {"gameMode": {"current": "skyrimse"},
                         "profiles": {"activeProfileId": "profile-id"}},
        }
        exported = vortex_files.vortex_state_to_export(
            state, LOGGER, "skyrimse", "profile-id", None,
            include_fomod=False, include_dependencies=False, include_mod_rules=False,
        )
        mod = exported["mods"][0]
        self.assertEqual(mod["categoryRecords"][0]["name"], "Body")
        self.assertEqual([item["name"] for item in mod["categoryRecords"][0]["path"]],
                         ["Appearance", "Body"])
        self.assertEqual(mod["unresolvedCategoryIds"], [])

    def test_vortex_category_catalog_does_not_cross_game_variants_sharing_nexus_domain(self):
        state = {
            "persistent": {
                "mods": {"skyrimvr": {
                    "active-id": {"attributes": {"customFileName": "VR Mod", "categoryId": "26"}},
                }},
                "profiles": {"profile-id": {
                    "name": "VR Profile", "gameId": "skyrimvr",
                    "modState": {"active-id": {"enabled": True}},
                }},
                "categories": {"skyrimspecialedition": {
                    "26": {"name": "Body", "order": 0},
                }},
            },
            "settings": {"gameMode": {"current": "skyrimvr"},
                         "profiles": {"activeProfileId": "profile-id"}},
        }
        exported = vortex_files.vortex_state_to_export(
            state, LOGGER, "skyrimvr", "profile-id", None,
            include_fomod=False, include_dependencies=False, include_mod_rules=False,
        )
        mod = exported["mods"][0]
        self.assertEqual(mod["categoryRecords"], [])
        self.assertEqual(mod["unresolvedCategoryIds"], ["26"])
        self.assertEqual(mod["categoryCatalogKeys"], [])

    def test_missing_vortex_category_is_resolved_and_logged_once_per_export_cache(self):
        logger = logging.getLogger("test.category-path-cache")
        logger.setLevel(logging.INFO)
        stream = StringIO()
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        try:
            cache = {}
            self.assertEqual(vortex_files._vortex_category_path({}, "1704", logger, cache=cache), [])
            self.assertEqual(vortex_files._vortex_category_path({}, "1704", logger, cache=cache), [])
            self.assertIn("1704", cache)
            self.assertEqual(stream.getvalue().count("Vortex category reference is missing"), 1)
        finally:
            logger.removeHandler(handler)
            handler.close()


if __name__ == "__main__":
    unittest.main()
