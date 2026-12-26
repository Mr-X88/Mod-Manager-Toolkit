# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import io
import logging
from pathlib import Path
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from mo2_vortex_bridge.vortex_files import (
    _inspect_fomod_archive,
    vortex_state_to_export,
)


class FomodArchiveCountercheckTests(unittest.TestCase):
    @staticmethod
    def _state():
        return {
            "persistent": {
                "mods": {
                    "skyrimse": {
                        "selection-known": {
                            "attributes": {
                                "customFileName": "Saved Choices Mod",
                                "archiveId": "archive-known",
                            },
                            "installerChoices": {
                                "type": "fomod",
                                "options": [{
                                    "name": "Install",
                                    "groups": [{
                                        "name": "Main",
                                        "choices": [{"name": "Option A", "idx": 0}],
                                    }],
                                }],
                            },
                        },
                        "marker-only": {
                            "attributes": {
                                "customFileName": "Marker Only Mod",
                                "archiveId": "archive-marker",
                            },
                            "installerChoices": {"type": "fomod"},
                        },
                    }
                },
                "profiles": {
                    "profile-1": {
                        "name": "Test Profile",
                        "gameId": "skyrimse",
                        "modState": {
                            "selection-known": {"enabled": True},
                            "marker-only": {"enabled": True},
                        },
                    }
                },
                "downloads": {
                    "files": {
                        "archive-known": {"localPath": "SavedChoices.7z"},
                        "archive-marker": {"localPath": "MarkerOnly.zip"},
                    }
                },
            },
            "settings": {
                "gameMode": {"current": "skyrimse"},
                "profiles": {"activeProfileId": "profile-1"},
            },
        }

    @staticmethod
    def _logger(name):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = False
        logger.setLevel(logging.DEBUG)
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setLevel(logging.DEBUG)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        logger.addHandler(handler)
        return logger, stream

    def test_disabled_countercheck_does_not_inspect_archives_or_emit_warnings(self):
        logger, stream = self._logger("test.fomod-countercheck-disabled")
        with patch(
            "mo2_vortex_bridge.vortex_files._verify_mod_fomod_installer",
            side_effect=AssertionError("archive inspection must not run when unchecked"),
        ) as verify:
            exported = vortex_state_to_export(
                self._state(), logger, "skyrimse", "profile-1", None,
                include_fomod=True, verify_fomod_archive=False,
            )

        verify.assert_not_called()
        self.assertNotIn("fomodArchiveCheckSummary", exported)
        self.assertNotIn("WARNING", stream.getvalue())
        saved_choices_mod = next(mod for mod in exported["mods"] if mod["name"] == "Saved Choices Mod")
        self.assertIn("selectionState", saved_choices_mod["fomod"])
        self.assertEqual(saved_choices_mod["fomod"]["selectionState"], "known")

    def test_enabled_check_runs_only_after_all_saved_installer_choices_are_read(self):
        logger, stream = self._logger("test.fomod-countercheck-enabled")
        events = []
        progress = []

        def find_choices(mod):
            events.append("read:" + mod["attributes"]["customFileName"])
            return mod.get("installerChoices"), "mod.installerChoices" if mod.get("installerChoices") else None

        def verify_archive(_state, _mod, _download, mod_id, _game_id, _snapshot, *, has_fomod_marker):
            events.append("verify:" + mod_id)
            self.assertEqual(events[:2], [
                "read:Saved Choices Mod",
                "read:Marker Only Mod",
            ])
            if mod_id == "selection-known":
                return {
                    "status": "present_module_config",
                    "source": "local_archive",
                    "archiveName": "SavedChoices.7z",
                    "moduleConfigPath": "Wrapper/FOMOD/ModuleConfig.xml",
                    "fomodFolderPath": "Wrapper/FOMOD",
                    "reader": "7zip",
                    "pathSource": "localPath:absolute",
                }
            self.assertTrue(has_fomod_marker)
            return {
                "status": "absent",
                "source": "local_archive",
                "archiveName": "MarkerOnly.zip",
                "reader": "python_zipfile",
                "pathSource": "localPath:absolute",
            }

        with patch("mo2_vortex_bridge.vortex_files._find_installer_choices", side_effect=find_choices), patch(
            "mo2_vortex_bridge.vortex_files._verify_mod_fomod_installer", side_effect=verify_archive
        ):
            exported = vortex_state_to_export(
                self._state(), logger, "skyrimse", "profile-1", None,
                include_fomod=True, verify_fomod_archive=True,
                progress_callback=lambda current, total, label, unit: progress.append(
                    (current, total, label, unit)
                ),
            )

        summary = exported["fomodArchiveCheckSummary"]
        self.assertEqual(events, [
            "read:Saved Choices Mod",
            "read:Marker Only Mod",
            "verify:selection-known",
            "verify:marker-only",
        ])
        self.assertEqual(summary["checkedModCount"], 2)
        self.assertEqual(summary["archiveConfigFoundCount"], 1)
        self.assertEqual(summary["archiveConfigMissingCount"], 1)
        self.assertEqual(summary["selectionAndArchiveMatchedCount"], 1)
        archive_progress = [item for item in progress if item[3] == "fomod_archive_check"]
        self.assertEqual([item[0] for item in archive_progress], [0, 1, 2])
        self.assertTrue(all(item[1] == 2 for item in archive_progress))
        self.assertEqual(summary["modsWithMissingFomodConfig"], [])
        self.assertEqual(summary["archivesWithoutConfigAndWithoutSavedSelectionsCount"], 1)
        self.assertEqual(
            [entry["modName"] for entry in summary["archivesWithoutConfigAndWithoutSavedSelections"]],
            ["Marker Only Mod"],
        )
        self.assertNotIn("FOMOD archive check mismatch: Launcher A has usable saved installer selections", stream.getvalue())
        self.assertIn("no ModuleConfig.xml in original archive and Launcher A has no usable saved installer selections", stream.getvalue())
        saved_choices_mod = next(mod for mod in exported["mods"] if mod["name"] == "Saved Choices Mod")
        self.assertEqual(saved_choices_mod["fomod"]["detection"]["moduleConfigPath"],
                         "Wrapper/FOMOD/ModuleConfig.xml")
        self.assertIn("FOMOD archive comparison summary", stream.getvalue())
        self.assertNotIn("FOMOD archive check mismatch", stream.getvalue())

    def test_no_source_fomod_records_falls_back_to_all_selected_archives_without_verify(self):
        state = self._state()
        for mod in state["persistent"]["mods"]["skyrimse"].values():
            mod.pop("installerChoices", None)
        logger, _stream = self._logger("test.fomod-countercheck-empty-source-dataset")
        checked = []

        def verify_archive(_state, _mod, _download, mod_id, _game_id, _snapshot, *, has_fomod_marker):
            checked.append(mod_id)
            self.assertFalse(has_fomod_marker)
            return {"status": "absent", "source": "local_archive", "archiveName": f"{mod_id}.zip"}

        with patch("mo2_vortex_bridge.vortex_files._verify_mod_fomod_installer", side_effect=verify_archive):
            exported = vortex_state_to_export(
                state, logger, "skyrimse", "profile-1", None,
                include_fomod=True, verify_fomod_archive=False,
                reconstruct_incomplete_fomod=False,
                convert_vortex_fomod_to_mo2_plus=False,
            )

        summary = exported["fomodArchiveCheckSummary"]
        self.assertEqual(set(checked), {"selection-known", "marker-only"})
        self.assertEqual(summary["scanScope"], "all_selected_mod_archives_no_source_fomod_records")
        self.assertEqual(summary["sourceDatasetRecordCount"], 0)
        self.assertEqual(summary["checkedModCount"], 2)

    def test_supplement_checks_only_vortex_mods_with_saved_group_selections(self):
        state = self._state()
        # An empty choices array is nevertheless a real saved group selection.
        state["persistent"]["mods"]["skyrimse"]["selection-known"]["installerChoices"] = {
            "type": "fomod",
            "options": [{"name": "Main", "groups": [{"name": "Texture", "choices": []}]}],
        }
        # This second member has a marker, but no group-level saved selection.
        state["persistent"]["mods"]["skyrimse"]["marker-only"]["installerChoices"] = {"type": "fomod"}
        logger, _stream = self._logger("test.fomod-countercheck-supplement-scope")
        archive_path = Path(tempfile.gettempdir()) / "mmt-fomod-supplement-scope.zip"
        archive_path.write_bytes(b"stub")
        checked = []
        converted = []

        def verify_archive(_state, _mod, _download, mod_id, _game_id, _snapshot, *, has_fomod_marker):
            checked.append(mod_id)
            self.assertTrue(has_fomod_marker)
            return {
                "status": "present_module_config", "source": "local_archive",
                "archiveName": f"{mod_id}.zip", "moduleConfigPath": "fomod/ModuleConfig.xml",
            }

        def convert(raw, _archive, _logger):
            converted.append(raw)
            return ({"steps": []}, {"status": "converted", "reason": "test"})

        try:
            with patch("mo2_vortex_bridge.vortex_files._verify_mod_fomod_installer", side_effect=verify_archive), \
                 patch("mo2_vortex_bridge.vortex_files._resolve_vortex_download_archive",
                       return_value=(archive_path, {"reason": None})), \
                 patch("mo2_vortex_bridge.fomod_reconstruction.read_fomod_module_config_identity",
                       return_value={"moduleConfigIdentityState": "verified", "moduleConfigSha256": "a" * 64}), \
                 patch("mo2_vortex_bridge.fomod_conversion.convert_vortex_choices_to_mo2_fomod_plus",
                       side_effect=convert):
                exported = vortex_state_to_export(
                    state, logger, "skyrimse", "profile-1", None,
                    include_fomod=True, verify_fomod_archive=False,
                    reconstruct_incomplete_fomod=False,
                    convert_vortex_fomod_to_mo2_plus=True,
                )
        finally:
            archive_path.unlink(missing_ok=True)

        summary = exported["fomodArchiveCheckSummary"]
        self.assertEqual(checked, ["selection-known"])
        self.assertEqual(len(converted), 1)
        self.assertEqual(converted[0]["options"][0]["groups"][0]["choices"], [])
        self.assertEqual(summary["scanScope"], "source_fomod_records_only")
        self.assertEqual(summary["checkedModCount"], 1)
        self.assertEqual(summary["mo2FomodPlusConversionCount"], 1)

    def test_reconstruct_checks_only_source_records_marked_partial(self):
        state = self._state()
        logger, _stream = self._logger("test.fomod-countercheck-reconstruct-scope")
        checked = []

        def verify_archive(_state, _mod, _download, mod_id, _game_id, _snapshot, *, has_fomod_marker):
            checked.append(mod_id)
            return {"status": "absent", "source": "local_archive", "archiveName": f"{mod_id}.zip"}

        with patch("mo2_vortex_bridge.vortex_files._verify_mod_fomod_installer", side_effect=verify_archive):
            exported = vortex_state_to_export(
                state, logger, "skyrimse", "profile-1", None,
                include_fomod=True, verify_fomod_archive=False,
                reconstruct_incomplete_fomod=True,
                convert_vortex_fomod_to_mo2_plus=False,
            )

        summary = exported["fomodArchiveCheckSummary"]
        self.assertEqual(checked, ["marker-only"])
        self.assertEqual(summary["scanScope"], "source_fomod_records_only")
        self.assertEqual(summary["checkedModCount"], 1)

    def test_archive_reader_finds_module_config_but_not_unrelated_fomod_files(self):
        with tempfile.TemporaryDirectory() as temp:
            archive_path = Path(temp) / "test.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("Wrapper/FOMOD/Info.xml", "info")
                archive.writestr("Wrapper/FOMOD/ModuleConfig.xml", "config")

            result = _inspect_fomod_archive(archive_path)

        self.assertEqual(result["status"], "present_module_config")
        self.assertEqual(result["moduleConfigPath"], "Wrapper/FOMOD/ModuleConfig.xml")
        self.assertEqual(result["fomodFolderPath"], "Wrapper/FOMOD")

    def test_archive_missing_config_without_vortex_fomod_marker_is_not_reported_as_missing(self):
        state = self._state()
        # The marker-only entry is deliberately changed to a mod with no marker.
        state["persistent"]["mods"]["skyrimse"]["marker-only"].pop("installerChoices")
        logger, _stream = self._logger("test.fomod-countercheck-no-marker")

        def verify_archive(_state, _mod, _download, mod_id, _game_id, _snapshot, *, has_fomod_marker):
            if mod_id == "selection-known":
                self.assertTrue(has_fomod_marker)
                return {
                    "status": "present_module_config", "source": "local_archive",
                    "archiveName": "SavedChoices.7z", "moduleConfigPath": "fomod/ModuleConfig.xml",
                }
            self.assertFalse(has_fomod_marker)
            return {"status": "absent", "source": "local_archive", "archiveName": "no-fomod.zip"}

        with patch("mo2_vortex_bridge.vortex_files._verify_mod_fomod_installer", side_effect=verify_archive):
            exported = vortex_state_to_export(
                state, logger, "skyrimse", "profile-1", None,
                include_fomod=True, verify_fomod_archive=True,
            )

        summary = exported["fomodArchiveCheckSummary"]
        self.assertEqual(summary["archiveConfigMissingCount"], 1)
        self.assertEqual(summary["modsWithMissingFomodConfig"], [])
        self.assertEqual(summary["archivesWithoutConfigAndWithoutSavedSelectionsCount"], 1)


    def test_empty_installer_group_is_preserved_as_saved_selection_data_until_module_config_validation(self):
        state = self._state()
        state["persistent"]["mods"]["skyrimse"]["selection-known"]["installerChoices"] = {
            "type": "fomod",
            "options": [{"name": "Install", "groups": [{"name": "Main", "choices": []}]}],
        }
        logger, stream = self._logger("test.fomod-countercheck-empty-selections")

        def verify_archive(_state, _mod, _download, mod_id, _game_id, _snapshot, *, has_fomod_marker):
            if mod_id == "selection-known":
                self.assertTrue(has_fomod_marker)
                return {
                    "status": "absent", "source": "local_archive",
                    "archiveName": "SavedChoices.7z",
                }
            return {
                "status": "absent", "source": "local_archive",
                "archiveName": "MarkerOnly.zip",
            }

        with patch("mo2_vortex_bridge.vortex_files._verify_mod_fomod_installer", side_effect=verify_archive):
            exported = vortex_state_to_export(
                state, logger, "skyrimse", "profile-1", None,
                include_fomod=True, verify_fomod_archive=True,
            )

        summary = exported["fomodArchiveCheckSummary"]
        self.assertEqual(summary["modsWithMissingFomodConfig"], [])
        self.assertEqual(summary["archivesWithoutConfigAndWithoutSavedSelectionsCount"], 1)
        self.assertIn("FOMOD archive check informational: Launcher A has usable saved installer selections", stream.getvalue())
        empty_group_mod = next(mod for mod in exported["mods"] if mod["name"] == "Saved Choices Mod")
        self.assertEqual(empty_group_mod["fomod"]["selectionState"], "known")
        self.assertEqual(empty_group_mod["fomod"]["selections"][0]["selectedPlugins"], [])

    def test_unverified_marker_without_saved_selections_is_informational(self):
        logger, stream = self._logger("test.fomod-countercheck-unverified-marker")

        def verify_archive(_state, _mod, _download, mod_id, _game_id, _snapshot, *, has_fomod_marker):
            if mod_id == "selection-known":
                return {
                    "status": "present_module_config", "source": "local_archive",
                    "archiveName": "SavedChoices.7z", "moduleConfigPath": "fomod/ModuleConfig.xml",
                }
            self.assertTrue(has_fomod_marker)
            return {
                "status": "unverified", "source": "local_archive",
                "archiveName": "MarkerOnly.zip", "reason": "archive_path_not_found",
            }

        with patch("mo2_vortex_bridge.vortex_files._verify_mod_fomod_installer", side_effect=verify_archive):
            exported = vortex_state_to_export(
                self._state(), logger, "skyrimse", "profile-1", None,
                include_fomod=True, verify_fomod_archive=True,
            )

        summary = exported["fomodArchiveCheckSummary"]
        self.assertEqual(summary["archiveUnverifiedCount"], 1)
        self.assertEqual(summary["modsWithMissingFomodConfig"], [])
        self.assertNotIn("FOMOD archive check could not verify a mod with usable saved installer selections", stream.getvalue())
        self.assertIn("could not inspect archive without usable saved installer selections", stream.getvalue())

    def test_saved_selections_without_archive_config_are_informational_only(self):
        logger, stream = self._logger("test.fomod-countercheck-saved-choices-no-config-info")

        def verify_archive(_state, _mod, _download, mod_id, _game_id, _snapshot, *, has_fomod_marker):
            if mod_id == "selection-known":
                self.assertTrue(has_fomod_marker)
            return {
                "status": "absent", "source": "local_archive",
                "archiveName": f"{mod_id}.7z",
            }

        with patch("mo2_vortex_bridge.vortex_files._verify_mod_fomod_installer", side_effect=verify_archive):
            exported = vortex_state_to_export(
                self._state(), logger, "skyrimse", "profile-1", None,
                include_fomod=True, verify_fomod_archive=True,
            )

        summary = exported["fomodArchiveCheckSummary"]
        self.assertEqual(summary["savedSelectionsWithoutConfigCount"], 1)
        self.assertEqual(
            [entry["modName"] for entry in summary["archivesWithSavedSelectionsButNoConfig"]],
            ["Saved Choices Mod"],
        )
        self.assertEqual(summary["modsWithMissingFomodConfig"], [])
        self.assertIn(
            "INFO FOMOD archive check informational: Launcher A has usable saved installer selections",
            stream.getvalue(),
        )
        self.assertNotIn(
            "WARNING FOMOD archive check informational: Launcher A has usable saved installer selections",
            stream.getvalue(),
        )
        self.assertNotIn(
            "WARNING FOMOD archive check mismatch: Launcher A has usable saved installer selections",
            stream.getvalue(),
        )

    def test_archive_config_without_saved_vortex_selections_is_reported_separately(self):
        logger, stream = self._logger("test.fomod-countercheck-config-no-choices")

        def verify_archive(_state, _mod, _download, mod_id, _game_id, _snapshot, *, has_fomod_marker):
            if mod_id == "selection-known":
                return {
                    "status": "present_module_config", "source": "local_archive",
                    "archiveName": "SavedChoices.7z", "moduleConfigPath": "fomod/ModuleConfig.xml",
                }
            self.assertTrue(has_fomod_marker)
            return {
                "status": "present_module_config", "source": "local_archive",
                "archiveName": "MarkerOnly.zip", "moduleConfigPath": "fomod/ModuleConfig.xml",
            }

        with patch("mo2_vortex_bridge.vortex_files._verify_mod_fomod_installer", side_effect=verify_archive):
            exported = vortex_state_to_export(
                self._state(), logger, "skyrimse", "profile-1", None,
                include_fomod=True, verify_fomod_archive=True,
            )

        summary = exported["fomodArchiveCheckSummary"]
        self.assertEqual(summary["archiveConfigFoundCount"], 2)
        self.assertEqual(summary["archiveConfigWithoutSavedSelectionsCount"], 1)
        self.assertEqual(
            [entry["modName"] for entry in summary["archivesWithConfigButNoSavedSelections"]],
            ["Marker Only Mod"],
        )
        self.assertIn(
            "WARNING FOMOD archive check warning: original archive contains fomod/ModuleConfig.xml, but Launcher A has no usable saved installer selections",
            stream.getvalue(),
        )


if __name__ == "__main__":
    unittest.main()


def test_vortex_marker_with_missing_choices_reconstructs_only_after_batch_approval():
    from datetime import datetime, timezone

    from mo2_vortex_bridge.vortex_files import VortexStateFile

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        download_dir = root / "downloads"
        staging_dir = root / "skyrimse" / "mods" / "Example Mod"
        (staging_dir / "textures").mkdir(parents=True)
        (staging_dir / "textures" / "armor.dds").write_bytes(b"2k-content")
        download_dir.mkdir(parents=True)
        archive_path = download_dir / "Example.zip"
        xml = b'''<config><installSteps><installStep name="Main"><optionalFileGroups>
<group name="Textures" type="SelectExactlyOne"><plugins>
<plugin name="2K"><files><file source="choices/2k.dds" destination="textures/armor.dds" /></files></plugin>
<plugin name="4K"><files><file source="choices/4k.dds" destination="textures/armor.dds" /></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>'''
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("fomod/ModuleConfig.xml", xml)
            archive.writestr("choices/2k.dds", b"2k-content")
            archive.writestr("choices/4k.dds", b"4k-content-is-longer")

        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "marker-only": {
                        "id": "marker-only", "installationPath": "Example Mod",
                        "attributes": {"customFileName": "Example Mod", "archiveId": "archive-1"},
                        "installerChoices": {"type": "fomod"},
                    },
                }},
                "profiles": {"profile-1": {
                    "name": "Test", "gameId": "skyrimse",
                    "modState": {"marker-only": {"enabled": True}},
                }},
                "downloads": {"files": {"archive-1": {"localPath": "Example.zip"}}},
            },
            "settings": {
                "profiles": {"activeProfileId": "profile-1"},
                "downloads": {"path": "{USERDATA}/downloads"},
            },
        }
        snapshot = VortexStateFile(
            path=root / "state.v2", root=root, kind="snapshot",
            modified_at=datetime.now(timezone.utc), age_seconds=0.0,
        )
        logger, _stream = FomodArchiveCountercheckTests._logger("test.vortex-staging-reconstruction")

        exported = vortex_state_to_export(
            state, logger, "skyrimse", "profile-1", snapshot,
            include_fomod=True, include_dependencies=False,
            verify_fomod_archive=True, reconstruct_incomplete_fomod=True,
            fomod_enrichment_callback=lambda plan: "no",
        )

        result = exported["mods"][0]["fomod"]
        assert result["selectionState"] == "known"
        assert result["selectionSource"] == "reconstructed_from_installed_files"
        assert result["selections"][0]["selectedPlugins"] == ["2K"]
        assert result["reconstruction"]["methodName"] == "File Assignment"
        assert exported["fomodArchiveCheckSummary"]["reconstructionDecision"] == "yes"
        assert exported["fomodArchiveCheckSummary"]["reconstructedCount"] == 1


def test_vortex_marker_is_not_reconstructed_during_read_only_profile_scan():
    from datetime import datetime, timezone
    from unittest.mock import patch

    from mo2_vortex_bridge.vortex_files import VortexStateFile

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        state = {
            "persistent": {
                "mods": {"skyrimse": {
                    "marker-only": {
                        "id": "marker-only", "installationPath": "Missing Mod Folder",
                        "attributes": {"customFileName": "Missing Mod Folder", "archiveId": "archive-1"},
                        "installerChoices": {"type": "fomod"},
                    },
                }},
                "profiles": {"profile-1": {
                    "name": "Test", "gameId": "skyrimse",
                    "modState": {"marker-only": {"enabled": True}},
                }},
                "downloads": {"files": {"archive-1": {"localPath": "Missing.zip"}}},
            },
            "settings": {"profiles": {"activeProfileId": "profile-1"}},
        }
        snapshot = VortexStateFile(
            path=root / "state.v2", root=root, kind="snapshot",
            modified_at=datetime.now(timezone.utc), age_seconds=0.0,
        )
        logger, _stream = FomodArchiveCountercheckTests._logger("test.vortex-marker-read-only")
        with patch("mo2_vortex_bridge.fomod_reconstruction.reconstruct_fomod_from_installed_files") as reconstruct:
            exported = vortex_state_to_export(
                state, logger, "skyrimse", "profile-1", snapshot,
                include_fomod=True, include_dependencies=False, verify_fomod_archive=False,
            )
        reconstruct.assert_not_called()
        assert exported["mods"][0]["fomod"]["selectionState"] != "known"


def test_enabled_archive_check_attaches_module_config_sha256_without_changing_saved_choices(tmp_path):
    import hashlib

    archive_path = tmp_path / "saved-choices.7z"
    module_config = b"<config><installSteps /></config>"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", module_config)
    expected_hash = hashlib.sha256(module_config).hexdigest()
    logger, _stream = FomodArchiveCountercheckTests._logger("test.fomod-countercheck-module-config-hash")

    detection = {
        "status": "present_module_config", "source": "local_archive",
        "archiveName": archive_path.name, "moduleConfigPath": "fomod/ModuleConfig.xml",
    }
    with patch("mo2_vortex_bridge.vortex_files._verify_mod_fomod_installer", return_value=detection), \
         patch("mo2_vortex_bridge.vortex_files._resolve_vortex_download_archive",
               return_value=(archive_path, {"reason": None})):
        exported = vortex_state_to_export(
            FomodArchiveCountercheckTests._state(), logger, "skyrimse", "profile-1", None,
            include_fomod=True, verify_fomod_archive=True,
        )

    saved = next(mod for mod in exported["mods"] if mod["name"] == "Saved Choices Mod")
    assert saved["fomod"]["selectionState"] == "known"
    assert saved["fomod"]["moduleConfigSha256"] == expected_hash
    assert saved["fomod"]["moduleConfigIdentityState"] == "verified"
    assert exported["fomodArchiveCheckSummary"]["moduleConfigIdentityVerifiedCount"] == 2
