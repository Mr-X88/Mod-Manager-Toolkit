# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from mo2_vortex_bridge.vortex_direct import (
    _cli_merge_readback_patch_is_repairable,
    _read_vortex_setting_value_from_leveldb,
    _verify_vortex_profile_readback,
    _vortex_expected_value_matches,
    _vortex_order_rule_readback_ok,
    find_running_mod_managers,
)


class _FakeIterator:
    def __init__(self, rows):
        self.rows = rows
        self.closed = False

    def __iter__(self):
        return iter(self.rows)

    def close(self):
        self.closed = True


class _FakeDB:
    def __init__(self, _path, **_kwargs):
        self.rows = [
            (b"persistent###mods###skyrimse###mod-a###attributes###modName", b'"Mod A"'),
            (b"persistent###mods###skyrimse###mod-a###attributes###version", b'"1.0"'),
        ]
        self.iterator_object = None
        self.closed = False

    def iterator(self, prefix=None):
        prefix = prefix or b""
        rows = [row for row in self.rows if row[0].startswith(prefix)]
        self.iterator_object = _FakeIterator(rows)
        return self.iterator_object

    def close(self):
        self.closed = True


def _profile_cli_output():
    return "\n".join([
        'persistent.profiles.profile-a.name = "Imported Profile"',
        'persistent.profiles.profile-a.gameId = "skyrimse"',
        'persistent.profiles.profile-a.modState.mod-a.enabled = true',
    ])


class VortexCliReadbackTests(unittest.TestCase):
    def test_metadata_comparison_reconstructs_nested_cli_array_paths(self):
        expected = {
            "status": "fetched",
            "nexusRequirements": [
                {"modId": "46311", "modName": "HIMBO Core"},
                {"modId": "46311", "modName": "HIMBO Refits"},
            ],
            "primaryFileIds": ["731729", "723288"],
            "pagination": {"totalCount": 2, "fetchedCount": 2},
        }
        cli_flattened = {
            "status": "fetched",
            "nexusRequirements": {
                "0": {"modId": "46311", "modName": "HIMBO Core"},
                "1": {"modId": "46311", "modName": "HIMBO Refits"},
            },
            "primaryFileIds": {"0": "731729", "1": "723288"},
            "pagination": {"totalCount": 2, "fetchedCount": 2},
        }
        self.assertTrue(_vortex_expected_value_matches(expected, cli_flattened))

    def test_metadata_comparison_accepts_omitted_empty_arrays_from_vortex_flattening(self):
        # Empty lists and dictionaries do not generate state.v2/--get leaf
        # rows, so the decoded read-back may omit these keys entirely.
        expected = {
            "status": "lookup_failed",
            "nexusRequirements": [],
            "dlcRequirements": [],
            "nexusModFiles": [],
            "primaryFileIds": [],
            "pagination": {"fetchedCount": 0},
            "mod": {},
        }
        actual = {
            "status": "lookup_failed",
            "pagination": {"fetchedCount": 0},
        }
        self.assertTrue(_vortex_expected_value_matches(expected, actual))
        self.assertTrue(_vortex_expected_value_matches([], None))

    def test_metadata_comparison_still_rejects_nonempty_or_unexpected_arrays(self):
        expected_empty = {"nexusRequirements": []}
        self.assertFalse(_vortex_expected_value_matches(
            expected_empty, {"nexusRequirements": [{"modId": "46311"}]}
        ))
        expected_nonempty = {"nexusRequirements": [{"modId": "46311"}]}
        self.assertFalse(_vortex_expected_value_matches(expected_nonempty, {}))

    def test_metadata_comparison_does_not_hide_missing_or_reordered_array_entries(self):
        expected = {"requirements": [{"modId": "10"}, {"modId": "20"}]}
        missing = {"requirements": {"0": {"modId": "10"}}}
        reordered = {"requirements": {"0": {"modId": "20"}, "1": {"modId": "10"}}}
        sparse = {"requirements": {"0": {"modId": "10"}, "2": {"modId": "20"}}}
        self.assertFalse(_vortex_expected_value_matches(expected, missing))
        self.assertFalse(_vortex_expected_value_matches(expected, reordered))
        self.assertFalse(_vortex_expected_value_matches(expected, sparse))

    def test_cli_readback_accepts_nexus_page_requirement_arrays_from_flattened_paths(self):
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp)
            expected_page = {
                "status": "fetched",
                "nexusRequirements": [
                    {"modId": "46311", "modName": "HIMBO Core"},
                    {"modId": "46311", "modName": "HIMBO Refits"},
                ],
                "primaryFileIds": ["731729", "723288"],
            }
            mods_output = "\n".join([
                'persistent.mods.skyrimse.mod-a.id = "mod-a"',
                'persistent.mods.skyrimse.mod-a.attributes.mvtbNexusModPageRequirements.status = "fetched"',
                'persistent.mods.skyrimse.mod-a.attributes.mvtbNexusModPageRequirements.nexusRequirements.0.modId = "46311"',
                'persistent.mods.skyrimse.mod-a.attributes.mvtbNexusModPageRequirements.nexusRequirements.0.modName = "HIMBO Core"',
                'persistent.mods.skyrimse.mod-a.attributes.mvtbNexusModPageRequirements.nexusRequirements.1.modId = "46311"',
                'persistent.mods.skyrimse.mod-a.attributes.mvtbNexusModPageRequirements.nexusRequirements.1.modName = "HIMBO Refits"',
                'persistent.mods.skyrimse.mod-a.attributes.mvtbNexusModPageRequirements.primaryFileIds.0 = "731729"',
                'persistent.mods.skyrimse.mod-a.attributes.mvtbNexusModPageRequirements.primaryFileIds.1 = "723288"',
            ])

            def runner(command, **_kwargs):
                path = command[-1]
                stdout = _profile_cli_output() if path == "persistent.profiles.profile-a" else mods_output
                return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

            result = _verify_vortex_profile_readback(
                runner, Path("Vortex.exe"), user_data, "profile-a", "Imported Profile",
                "skyrimse", ["mod-a"], logging.getLogger("test.vortex-cli-nexus-page-arrays"),
                platform_name="nt",
                expected_mod_metadata={"mod-a": {"mvtbNexusModPageRequirements": expected_page}},
            )

            self.assertTrue(result["mod_records_verified"])
            self.assertEqual(result["missing_record_keys"], [])
            self.assertEqual(result["mod_metadata_mismatches"], [])

    def test_cli_readback_still_fails_when_nexus_page_requirement_data_was_lost(self):
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp)
            mods_output = "\n".join([
                'persistent.mods.skyrimse.mod-a.id = "mod-a"',
                'persistent.mods.skyrimse.mod-a.attributes.mvtbNexusModPageRequirements.status = "fetched"',
                'persistent.mods.skyrimse.mod-a.attributes.mvtbNexusModPageRequirements.nexusRequirements.0.modId = "46311"',
            ])

            def runner(command, **_kwargs):
                path = command[-1]
                stdout = _profile_cli_output() if path == "persistent.profiles.profile-a" else mods_output
                return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

            result = _verify_vortex_profile_readback(
                runner, Path("Vortex.exe"), user_data, "profile-a", "Imported Profile",
                "skyrimse", ["mod-a"], logging.getLogger("test.vortex-cli-nexus-page-missing"),
                platform_name="nt",
                expected_mod_metadata={"mod-a": {"mvtbNexusModPageRequirements": {
                    "status": "fetched",
                    "nexusRequirements": [{"modId": "46311"}, {"modId": "99999"}],
                }}},
            )

            self.assertEqual(
                result["mod_metadata_mismatches"],
                ["mod-a:mvtbNexusModPageRequirements"],
            )

    def test_production_style_preferred_leveldb_readback_never_starts_vortex_cli(self):
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp)
            (user_data / "state.v2").mkdir()

            class ReadbackDB(_FakeDB):
                def __init__(self, _path, **_kwargs):
                    self.rows = [
                        (b"persistent###profiles###profile-a###name", b'"Imported Profile"'),
                        (b"persistent###profiles###profile-a###gameId", b'"skyrimse"'),
                        (b"persistent###profiles###profile-a###values###features###local_saves", b"true"),
                        (b"persistent###profiles###profile-a###modState###mod-a###enabled", b"true"),
                        (b"persistent###mods###skyrimse###mod-a###id", b'"mod-a"'),
                    ]
                    self.iterator_object = None
                    self.closed = False

            def runner(*_args, **_kwargs):
                raise AssertionError("Vortex --get must not be launched for production read-back")

            result = _verify_vortex_profile_readback(
                runner, Path("Vortex.exe"), user_data, "profile-a", "Imported Profile",
                "skyrimse", ["mod-a"], logging.getLogger("test.vortex-leveldb-only-readback"),
                platform_name="nt",
                expected_profile_features={"local_saves": True},
                db_factory=lambda *_a, **_k: ReadbackDB(str(user_data / "state.v2")),
                prefer_leveldb=True,
            )

            self.assertTrue(result["profile_ok"])
            self.assertTrue(result["profile_name_ok"])
            self.assertTrue(result["profile_game_ok"])
            self.assertTrue(result["profile_features_ok"])
            self.assertEqual(result["missing_profile_keys"], [])
            self.assertTrue(result["mod_records_verified"])
            self.assertEqual(result["missing_record_keys"], [])
            self.assertEqual(result["profile_verification_source"], "state.v2 read-only verification")

    def test_manager_preflight_cross_checks_powershell_when_tasklist_misses_vortex(self):
        calls = []

        def runner(command, **_kwargs):
            calls.append(command[0])
            if command[0] == "tasklist":
                return SimpleNamespace(stdout="", stderr="", returncode=0)
            if command[0] == "powershell.exe":
                return SimpleNamespace(stdout="Vortex.exe\n", stderr="", returncode=0)
            raise AssertionError(command)

        found = find_running_mod_managers(runner=runner, platform_name="nt")
        self.assertEqual(found, ["Vortex"])
        self.assertEqual(calls, ["tasklist", "powershell.exe"])

    def test_empty_mods_get_uses_read_only_state_v2_fallback(self):
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp)
            (user_data / "state.v2").mkdir()
            fake_db = _FakeDB(str(user_data / "state.v2"))

            def runner(command, **_kwargs):
                path = command[-1]
                if path == "persistent.profiles.profile-a":
                    stdout = _profile_cli_output()
                elif path == "persistent.mods.skyrimse":
                    stdout = ""
                else:
                    raise AssertionError(f"Unexpected --get path: {path}")
                return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

            result = _verify_vortex_profile_readback(
                runner, Path("Vortex.exe"), user_data, "profile-a", "Imported Profile",
                "skyrimse", ["mod-a"], logging.getLogger("test.vortex-cli-readback"),
                platform_name="nt", db_factory=lambda *_a, **_k: fake_db,
            )

            self.assertTrue(result["profile_ok"])
            self.assertTrue(result["mod_records_verified"])
            self.assertEqual(result["mod_records_source"], "state.v2 read-only fallback")
            self.assertEqual(result["missing_profile_keys"], [])
            self.assertEqual(result["missing_record_keys"], [])
            self.assertEqual(result["mod_record_keys"], {"mod-a"})
            self.assertTrue(fake_db.iterator_object.closed)
            self.assertTrue(fake_db.closed)

    def test_profile_and_modstate_use_state_v2_when_cli_returns_electron_startup_logs(self):
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp)
            (user_data / "state.v2").mkdir()

            class ProfileDB(_FakeDB):
                def __init__(self, _path, **_kwargs):
                    self.rows = [
                        (b"persistent###profiles###profile-a###name", b'"Imported Profile"'),
                        (b"persistent###profiles###profile-a###gameId", b'"skyrimse"'),
                        (b"persistent###profiles###profile-a###modState###mod-a###enabled", b'true'),
                        (b"persistent###mods###skyrimse###mod-a###attributes###modName", b'"Mod A"'),
                    ]
                    self.iterator_object = None
                    self.closed = False

            fake_db = ProfileDB(str(user_data / "state.v2"))

            def runner(command, **_kwargs):
                return SimpleNamespace(
                    stdout="BROKEN LOGGING: debug using load paths for stylesheet compilation",
                    stderr="BROKEN LOGGING: info Main process extensions IPC handler registered",
                    returncode=0,
                )

            result = _verify_vortex_profile_readback(
                runner, Path("Vortex.exe"), user_data, "profile-a", "Imported Profile",
                "skyrimse", ["mod-a"], logging.getLogger("test.vortex-profile-state-fallback"),
                platform_name="nt", db_factory=lambda *_a, **_k: fake_db,
            )

            self.assertTrue(result["profile_ok"])
            self.assertTrue(result["mod_records_verified"])
            self.assertEqual(result["profile_verification_source"], "state.v2 read-only fallback")
            self.assertEqual(result["mod_records_source"], "state.v2 read-only fallback")
            self.assertEqual(result["missing_profile_keys"], [])
            self.assertEqual(result["missing_record_keys"], [])

    def test_root_profiles_and_mods_hive_json_values_are_read_back_even_when_cli_fails(self):
        import json

        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp)
            (user_data / "state.v2").mkdir()
            profile = {
                "id": "profile-a",
                "name": "Imported Profile",
                "gameId": "skyrimse",
                "values": {"features": {
                    "local_game_settings": True,
                    "local_loot_rules": True,
                    "local_saves": True,
                }},
                "modState": {"mod-a": {"enabled": True}},
            }

            class RootHiveDB(_FakeDB):
                def __init__(self, _path, **_kwargs):
                    self.rows = [
                        (b"persistent###profiles", json.dumps({"profile-a": profile}).encode("utf-8")),
                        (b"persistent###mods", json.dumps({"skyrimse": {
                            "mod-a": {"id": "mod-a", "attributes": {"modName": "Mod A"}}
                        }}).encode("utf-8")),
                    ]
                    self.iterator_object = None
                    self.closed = False

            db_instances = []

            def db_factory(*args, **kwargs):
                instance = RootHiveDB(*args, **kwargs)
                db_instances.append(instance)
                return instance

            def runner(_command, **_kwargs):
                return SimpleNamespace(
                    stdout="BROKEN LOGGING: debug using load paths for stylesheet compilation",
                    stderr="BROKEN LOGGING: info Main process extensions IPC handler registered",
                    returncode=1,
                )

            result = _verify_vortex_profile_readback(
                runner, Path("Vortex.exe"), user_data, "profile-a", "Imported Profile",
                "skyrimse", ["mod-a"], logging.getLogger("test.vortex-root-hive-fallback"),
                platform_name="nt",
                expected_profile_features={
                    "local_game_settings": True,
                    "local_loot_rules": True,
                    "local_saves": True,
                },
                db_factory=db_factory,
            )

            self.assertTrue(result["profile_ok"], "state.v2 fallback should be authoritative when CLI exits non-zero")
            self.assertTrue(result["profile_name_ok"])
            self.assertTrue(result["profile_game_ok"])
            self.assertTrue(result["profile_features_ok"])
            self.assertTrue(result["mod_records_verified"])
            self.assertEqual(result["profile_verification_source"], "state.v2 read-only fallback")
            self.assertEqual(result["mod_records_source"], "state.v2 read-only fallback")
            self.assertEqual(result["missing_profile_keys"], [])
            self.assertEqual(result["missing_record_keys"], [])
            self.assertGreaterEqual(len(db_instances), 2)

    def test_active_selection_reads_back_from_root_settings_hive_when_cli_is_unavailable(self):
        import json

        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp)
            (user_data / "state.v2").mkdir()

            class SettingsDB(_FakeDB):
                def __init__(self, _path, **_kwargs):
                    self.rows = [(
                        b"settings",
                        json.dumps({
                            "profiles": {"activeProfileId": "profile-a"},
                            "gameMode": {"current": "skyrimse"},
                        }).encode("utf-8"),
                    )]
                    self.iterator_object = None
                    self.closed = False

            def db_factory(*args, **kwargs):
                return SettingsDB(*args, **kwargs)

            profile_id = _read_vortex_setting_value_from_leveldb(
                user_data, "settings.profiles.activeProfileId",
                logging.getLogger("test.vortex-active-profile-fallback"), db_factory=db_factory,
            )
            game_id = _read_vortex_setting_value_from_leveldb(
                user_data, "settings.gameMode.current",
                logging.getLogger("test.vortex-active-game-fallback"), db_factory=db_factory,
            )
            self.assertEqual(profile_id, "profile-a")
            self.assertEqual(game_id, "skyrimse")

    def test_missing_optional_game_mode_setting_is_logged_as_info(self):
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp)
            (user_data / "state.v2").mkdir()

            class SettingsDB(_FakeDB):
                def __init__(self, _path, **_kwargs):
                    self.rows = [(b"settings.profiles.activeProfileId", b'"profile-a"')]
                    self.iterator_object = None
                    self.closed = False

            logger = logging.getLogger("test.vortex-missing-optional-game-mode")
            with self.assertLogs(logger, level="INFO") as captured:
                value = _read_vortex_setting_value_from_leveldb(
                    user_data, "settings.gameMode.current", logger,
                    db_factory=lambda *_a, **_k: SettingsDB(str(user_data / "state.v2")),
                )

            self.assertIsNone(value)
            self.assertTrue(any("did not find optional path=settings.gameMode.current" in line
                                for line in captured.output))
            self.assertFalse(any(line.startswith("WARNING:") for line in captured.output))

    def test_cli_partial_merge_repair_requires_every_missing_item_in_transfer_patch(self):
        readback = {
            "missing_profile_keys": ["mod-b"],
            "missing_record_keys": ["mod-b"],
            "dependency_mismatches": [],
            "mod_records_verified": True,
        }
        patch = {
            "persistent": {
                "profiles": {"profile-a": {"modState": {"mod-a": {}, "mod-b": {}}}},
                "mods": {"skyrimse": {"mod-b": {"id": "mod-b"}}},
            }
        }
        readback["mod_rule_mismatches"] = ["mod-b"]
        readback["mod_metadata_mismatches"] = ["mod-b:version"]
        self.assertTrue(_cli_merge_readback_patch_is_repairable(
            readback, patch, "skyrimse", "profile-a", ["mod-a", "mod-b"],
        ))
        readback["mod_rule_mismatches"] = ["mod-not-in-patch"]
        self.assertFalse(_cli_merge_readback_patch_is_repairable(
            readback, patch, "skyrimse", "profile-a", ["mod-a", "mod-b"],
        ))
        readback["mod_rule_mismatches"] = ["mod-b"]
        patch["persistent"]["mods"]["skyrimse"].clear()
        self.assertFalse(_cli_merge_readback_patch_is_repairable(
            readback, patch, "skyrimse", "profile-a", ["mod-a", "mod-b"],
        ))

    def test_cli_readback_requires_direct_order_edges_when_mod_records_are_available(self):
        missing_edge = {
            "mod_records_verified": True,
            "order_rule_edge_verification": {
                "available": True, "expected_count": 1, "verified_count": 0,
                "missing": ["target-a -> target-b [<global>]"], "unexpected": [],
            },
            "order_rule_edge_mismatches": ["target-a -> target-b [<global>]"],
            "order_rule_edge_unexpected": [],
        }
        self.assertFalse(_vortex_order_rule_readback_ok(missing_edge))

        verified_edge = {
            "mod_records_verified": True,
            "order_rule_edge_verification": {
                "available": True, "expected_count": 1, "verified_count": 1,
                "missing": [], "unexpected": [],
            },
            "order_rule_edge_mismatches": [],
            "order_rule_edge_unexpected": [],
        }
        self.assertTrue(_vortex_order_rule_readback_ok(verified_edge))

        unavailable_edge_readback = {
            "mod_records_verified": True,
            "order_rule_edge_verification": {
                "available": False, "expected_count": 1, "verified_count": 0,
                "missing": [], "unexpected": [],
            },
        }
        self.assertFalse(_vortex_order_rule_readback_ok(unavailable_edge_readback))

    def test_cli_partial_merge_edge_only_mismatch_is_not_repairable_without_rule_rows(self):
        readback = {
            "missing_profile_keys": [],
            "missing_record_keys": [],
            "dependency_mismatches": [],
            "mod_records_verified": True,
            "mod_rule_mismatches": [],
            "mod_metadata_mismatches": [],
            "order_rule_edge_mismatches": ["target-a -> target-b [<global>]"],
            "order_rule_edge_unexpected": [],
        }
        patch = {
            "persistent": {
                "profiles": {"profile-a": {"modState": {"mod-a": {}}}},
                "mods": {"skyrimse": {"mod-a": {"id": "mod-a"}}},
            }
        }
        self.assertFalse(_cli_merge_readback_patch_is_repairable(
            readback, patch, "skyrimse", "profile-a", ["mod-a"],
        ))

        readback["mod_rule_mismatches"] = ["mod-a"]
        self.assertTrue(_cli_merge_readback_patch_is_repairable(
            readback, patch, "skyrimse", "profile-a", ["mod-a"],
        ))

    def test_unparseable_cli_and_unavailable_leveldb_does_not_claim_all_mods_missing(self):
        with tempfile.TemporaryDirectory() as temp:
            user_data = Path(temp)
            (user_data / "state.v2").mkdir()

            def runner(command, **_kwargs):
                path = command[-1]
                stdout = _profile_cli_output() if path == "persistent.profiles.profile-a" else ""
                return SimpleNamespace(stdout=stdout, stderr="", returncode=0)

            def unavailable_db(*_args, **_kwargs):
                raise RuntimeError("state.v2 reader unavailable")

            result = _verify_vortex_profile_readback(
                runner, Path("Vortex.exe"), user_data, "profile-a", "Imported Profile",
                "skyrimse", ["mod-a", "mod-b"], logging.getLogger("test.vortex-cli-no-fallback"),
                platform_name="nt", db_factory=unavailable_db,
            )

            self.assertFalse(result["mod_records_verified"])
            self.assertEqual(result["missing_record_keys"], [])
            self.assertIn("state.v2 reader unavailable", result["mod_records_verification_error"])


if __name__ == "__main__":
    unittest.main()
