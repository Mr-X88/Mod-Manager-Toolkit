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

            def track_fomod(ini, logger, mod_name, **kwargs):
                fomod_seen.append(mod_name)
                return original_fomod(ini, logger, mod_name, **kwargs)

            def track_dependency(value):
                dependency_seen.append(value)
                return original_dependency(value)

            with patch.object(companion, "_mo2_fomod_from_ini", side_effect=track_fomod), \
                 patch.object(companion, "_convert_dependency", side_effect=track_dependency):
                result = companion.export_mo2(
                    mods_dir, profile_dir, "skyrimspecialedition", "Source", None,
                    root / "source.mvtb", LOGGER,
                    selection={ "save_games": False, "game_settings": False},
                )

            self.assertEqual(fomod_seen, ["(Body) Active Mod"])
            self.assertEqual(len(dependency_seen), 1)
            self.assertEqual(result["selectedModRecordCount"], 1)
            self.assertEqual(result["activeOnlyStats"]["sourceInstalledModRecords"], 3)
            with zipfile.ZipFile(root / "source.mvtb", "r") as bundle:
                exported_manifest = json.loads(bundle.read("manifest.json").decode("utf-8"))
            self.assertEqual(exported_manifest["interchangeSchema"]["mods"][0]["name"], "(Body) Active Mod")
            self.assertEqual(
                exported_manifest["interchangeSchema"]["mods"][0]["extensions"]["mo2"]["sourceFolderName"],
                "(Body) Active Mod",
            )

            opted_in = companion.export_mo2(
                mods_dir, profile_dir, "skyrimspecialedition", "Source", None,
                root / "source-with-disabled.mvtb", LOGGER,
                selection={"transfer_deactivated_mods": True,
                           "save_games": False, "game_settings": False},
            )
            self.assertEqual(opted_in["selectedModRecordCount"], 2)
            with zipfile.ZipFile(root / "source-with-disabled.mvtb", "r") as bundle:
                opted_manifest = json.loads(bundle.read("manifest.json").decode("utf-8"))
            source_profile = opted_manifest["interchangeSchema"]["profiles"][0]
            record_by_id = {item["id"]: item for item in opted_manifest["interchangeSchema"]["mods"]}
            status_by_name = {
                record_by_id[item["modRef"]]["name"]: item["enabled"]
                for item in source_profile["mods"]
            }
            self.assertEqual(status_by_name, {
                "(Body) Active Mod": True,
                "(Body) Disabled Mod": False,
            })
            self.assertFalse(opted_manifest["extensions"]["desktopGui"]["activeOnly"])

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
        # FOMOD dataset existence is a manager-wide metadata preflight, so
        # both records are read; plugin/dependency work remains active-only.
        self.assertEqual(fomod_seen, ["Active Mod", "Disabled Mod"])
        self.assertEqual(dependency_seen, ["Active Mod"])

        opted_in = vortex_files.vortex_state_to_export(
            state, LOGGER, "skyrimse", "profile-id", None,
            include_fomod=False, include_dependencies=False,
            include_deactivated_mods=True,
        )
        self.assertEqual(
            [(mod["id"], mod["enabled"]) for mod in opted_in["mods"]],
            [("active-internal-id", True), ("disabled-internal-id", False)],
        )
        export_copy = {
            **opted_in,
            "transferSelection": {"transfer_deactivated_mods": True},
        }
        manifest, _extra = vortex_export_to_manifest(export_copy, LOGGER)
        self.assertEqual(len(manifest["mods"]), 2)
        self.assertEqual(
            sorted(entry["enabled"] for entry in manifest["profiles"][0]["mods"]),
            [False, True],
        )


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
        }, LOGGER)
        profile = manifest["profiles"][0]
        self.assertEqual([entry["modRef"] for entry in profile["mods"]], ["vortex-mod-0001-Active"])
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
        }, LOGGER)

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
                    root / "unused.mvtb", mods_dir, True, True, capture_logger,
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
        }, LOGGER)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            target = mods_dir / "Body Mod"
            target.mkdir(parents=True)
            (target / "meta.ini").write_text("[General]\nname=Body Mod\n", encoding="utf-8")
            result = companion.apply_to_mo2(
                root / "unused.mvtb", mods_dir, True, True, LOGGER,
                bundle_data=(manifest, {}),
                precomputed_target_by_mod_ref={manifest["mods"][0]["id"]: target},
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


    def test_mo2_fomod_plus_database_record_limits_reconstruction_archive_checks(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            downloads_dir = root / "downloads"
            profile_dir = root / "profiles" / "Source"
            mods_dir.mkdir()
            downloads_dir.mkdir()
            profile_dir.mkdir(parents=True)
            for name, mod_id, archive_name in (
                ("FOMOD Plus DB Mod", 123, "With-Plus-DB.zip"),
                ("No FOMOD Record Mod", 456, "Without-Plus-DB.zip"),
            ):
                folder = mods_dir / name
                folder.mkdir()
                (folder / "meta.ini").write_text(
                    f"[General]\nmodid={mod_id}\nversion=1.0\ninstallationFile={archive_name}\n",
                    encoding="utf-8",
                )
                (downloads_dir / archive_name).write_bytes(b"archive")
            (profile_dir / "modlist.txt").write_text(
                "+FOMOD Plus DB Mod\n+No FOMOD Record Mod\n", encoding="utf-8"
            )
            (root / "fomod.db").write_text(json.dumps([{
                "modId": 123,
                "displayName": "FOMOD Plus DB Mod",
                "options": [
                    {"name": "2K", "step": "Main", "group": "Texture", "selectionState": "Selected"},
                    {"name": "4K", "step": "Main", "group": "Texture", "selectionState": "Deselected"},
                ],
            }]), encoding="utf-8")

            identity_checks = []

            def fake_identity(archive_path, _logger):
                identity_checks.append(archive_path.name)
                return {"moduleConfigIdentityState": "not_present"}

            with patch(
                "mo2_vortex_bridge.fomod_reconstruction.read_fomod_module_config_identity",
                side_effect=fake_identity,
            ):
                result = companion.export_mo2(
                    mods_dir, profile_dir, "skyrimspecialedition", "Source", downloads_dir,
                    root / "source.mvtb", LOGGER,
                    selection={
                        "fomod": True, "fomod_archive_check": False,
                        "reconstruct_fomod": True, "vortex_fomod_to_mo2_plus": False,
                        "dependencies": False, "save_games": False,
                        "game_settings": False, "plugin_order": False,
                    },
                )

            self.assertEqual(identity_checks, ["With-Plus-DB.zip"])
            self.assertEqual(result["fomodEnrichment"]["archiveCheckScope"], "defective_mo2_fomod_plus_records_only")
            self.assertEqual(result["fomodEnrichment"]["sourceFomodPlusRecordCount"], 1)
            self.assertEqual(result["fomodEnrichment"]["archiveCheckCandidateCount"], 1)
            self.assertTrue(result["fomodEnrichment"]["enabled"])

    def test_mo2_without_any_fomod_plus_records_checks_all_selected_archives_even_with_options_off(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            downloads_dir = root / "downloads"
            profile_dir = root / "profiles" / "Source"
            mods_dir.mkdir()
            downloads_dir.mkdir()
            profile_dir.mkdir(parents=True)
            archive_names = ["First.zip", "Second.zip"]
            mod_names = ["First Mod", "Second Mod"]
            for index, (name, archive_name) in enumerate(zip(mod_names, archive_names), start=1):
                folder = mods_dir / name
                folder.mkdir()
                (folder / "meta.ini").write_text(
                    f"[General]\nmodid={100 + index}\nversion=1.0\ninstallationFile={archive_name}\n",
                    encoding="utf-8",
                )
                (downloads_dir / archive_name).write_bytes(b"archive")
            (profile_dir / "modlist.txt").write_text(
                "+First Mod\n+Second Mod\n", encoding="utf-8"
            )

            identity_checks = []

            def fake_identity(archive_path, _logger):
                identity_checks.append(archive_path.name)
                return {"moduleConfigIdentityState": "not_present"}

            with patch(
                "mo2_vortex_bridge.fomod_reconstruction.read_fomod_module_config_identity",
                side_effect=fake_identity,
            ):
                result = companion.export_mo2(
                    mods_dir, profile_dir, "skyrimspecialedition", "Source", downloads_dir,
                    root / "source.mvtb", LOGGER,
                    selection={
                        "fomod": True, "fomod_archive_check": False,
                        "reconstruct_fomod": False, "vortex_fomod_to_mo2_plus": False,
                        "dependencies": False, "save_games": False,
                        "game_settings": False, "plugin_order": False,
                    },
                )

            self.assertEqual(set(identity_checks), set(archive_names))
            self.assertEqual(result["fomodEnrichment"]["archiveCheckScope"], "all_selected_mod_archives_no_mo2_fomod_plus_records")
            self.assertEqual(result["fomodEnrichment"]["sourceFomodPlusRecordCount"], 0)
            self.assertEqual(result["fomodEnrichment"]["archiveCheckCandidateCount"], 2)
            self.assertTrue(result["fomodEnrichment"]["enabled"])


    def test_mo2_inactive_plus_record_prevents_empty_dataset_full_scan(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            downloads_dir = root / "downloads"
            profile_dir = root / "profiles" / "Source"
            mods_dir.mkdir()
            downloads_dir.mkdir()
            profile_dir.mkdir(parents=True)
            for name, archive_name, plus_data in (
                ("Active Without FOMOD", "Active.zip", None),
                ("Inactive With FOMOD", "Inactive.zip", {
                    "steps": [{"name": "Main", "groups": [{
                        "name": "Install", "plugins": [], "deselected": [],
                    }]}],
                }),
            ):
                folder = mods_dir / name
                folder.mkdir()
                content = (
                    f"[General]\nmodid={700 if 'Active' in name else 701}\n"
                    f"version=1.0\ninstallationFile={archive_name}\n"
                )
                if plus_data is not None:
                    content += "\n[Plugins]\nfomod%20plus\\fomod=" + json.dumps(plus_data) + "\n"
                (folder / "meta.ini").write_text(content, encoding="utf-8")
                (downloads_dir / archive_name).write_bytes(b"archive")
            (profile_dir / "modlist.txt").write_text(
                "+Active Without FOMOD\n-Inactive With FOMOD\n", encoding="utf-8"
            )
            identity_checks = []

            def fake_identity(archive_path, _logger):
                identity_checks.append(archive_path.name)
                return {"moduleConfigIdentityState": "not_present"}

            with patch(
                "mo2_vortex_bridge.fomod_reconstruction.read_fomod_module_config_identity",
                side_effect=fake_identity,
            ):
                result = companion.export_mo2(
                    mods_dir, profile_dir, "skyrimspecialedition", "Source", downloads_dir,
                    root / "source.mvtb", LOGGER,
                    selection={
                        "fomod": True, "fomod_archive_check": False,
                        "reconstruct_fomod": True, "vortex_fomod_to_mo2_plus": False,
                        "dependencies": False, "save_games": False,
                        "game_settings": False, "plugin_order": False,
                    },
                )

            self.assertEqual(identity_checks, [])
            self.assertTrue(result["fomodEnrichment"]["enabled"] is False)
            self.assertEqual(result["fomodEnrichment"]["archiveCheckCandidateCount"], 0)
            self.assertEqual(result["fomodEnrichment"]["sourceFomodPlusRecordCount"], 1)
            self.assertEqual(result["fomodEnrichment"]["archiveCheckScope"], "defective_mo2_fomod_plus_records_only")

    def test_vortex_manager_wide_fomod_record_prevents_empty_profile_fallback(self):
        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "selected-no-fomod": {
                        "archiveId": "selected-download",
                        "attributes": {"customFileName": "Selected No FOMOD"},
                    },
                    "inactive-has-fomod": {
                        "archiveId": "inactive-download",
                        "attributes": {"customFileName": "Inactive Has FOMOD"},
                        "installerChoices": {"type": "fomod", "options": [{
                            "name": "Main", "groups": [{"name": "Install", "choices": []}],
                        }]},
                    },
                }},
                "downloads": {"files": {
                    "selected-download": {"localPath": "Selected.zip"},
                    "inactive-download": {"localPath": "Inactive.zip"},
                }},
                "profiles": {"profile": {
                    "name": "Selected", "gameId": "skyrimse",
                    "modState": {
                        "selected-no-fomod": {"enabled": True},
                        "inactive-has-fomod": {"enabled": False},
                    },
                }},
            },
            "settings": {"gameMode": {"current": "skyrimse"},
                         "profiles": {"activeProfileId": "profile"}},
        }
        with patch(
            "mo2_vortex_bridge.vortex_files._verify_mod_fomod_installer",
            side_effect=AssertionError("manager-wide source data must prevent the no-record full scan"),
        ) as verify:
            exported = vortex_files.vortex_state_to_export(
                state, LOGGER, "skyrimse", "profile", None,
                include_fomod=True, verify_fomod_archive=False,
                reconstruct_incomplete_fomod=True,
                convert_vortex_fomod_to_mo2_plus=True,
            )
        verify.assert_not_called()
        self.assertEqual([mod["id"] for mod in exported["mods"]], ["selected-no-fomod"])
        self.assertNotIn("fomodArchiveCheckSummary", exported)


if __name__ == "__main__":
    unittest.main()
