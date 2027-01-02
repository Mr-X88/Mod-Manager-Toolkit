# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""The two Vortex write methods stay separate; the CLI method reaches the database last."""
from __future__ import annotations

import ast
import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_vortex_order_rule_storage import GAME, _manifest, _MemoryDb

from mo2_vortex_bridge import vortex_cli, vortex_database, vortex_direct
from mo2_vortex_bridge.vortex_direct import DirectVortexMigrationError
from mo2_vortex_bridge.vortex_leveldb import VortexLevelDBError, flatten_nested_dict

LOGGER = logging.getLogger("test.vortex_write_methods")
SOURCE = Path(vortex_direct.__file__).resolve().parent
DOTTED = "SkyUI v5.2-12604"


def local_imports(module: str) -> dict[str, set[str]]:
    """Return ``{module: imported names}`` for all package imports, also inside functions."""
    result: dict[str, set[str]] = {}
    for node in ast.walk(ast.parse((SOURCE / f"{module}.py").read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.level:
            for alias in node.names:
                result.setdefault(node.module or alias.name, set()).add(alias.name)
    return result


class SeparationTests(unittest.TestCase):
    def test_the_methods_and_the_shared_part_do_not_import_each_other(self):
        forbidden = {
            "vortex_database": {"vortex_cli", "vortex_cli_fallback"},
            "vortex_cli": {"vortex_database"},
            "vortex_cli_fallback": {"vortex_cli", "vortex_database"},
            "vortex_transfer_steps": {"vortex_cli", "vortex_cli_fallback", "vortex_database"},
            "vortex_direct": {"vortex_cli", "vortex_cli_fallback", "vortex_database"},
        }
        for module, names in forbidden.items():
            with self.subTest(module=module):
                self.assertFalse(names & set(local_imports(module)))

    def test_only_the_fallback_module_opens_the_database_for_the_cli_method(self):
        self.assertEqual(local_imports("vortex_cli")["vortex_leveldb"], {"VortexLevelDBError"})
        users = {path.stem for path in SOURCE.glob("*.py") if "vortex_cli_fallback" in local_imports(path.stem)}
        self.assertEqual(users, {"vortex_cli"})


class CommandLineFormatTests(unittest.TestCase):
    def test_dots_in_names_are_escaped_and_restored(self):
        self.assertEqual(
            vortex_cli.cli_path(("persistent", "mods", GAME, DOTTED)), rf"persistent.mods.{GAME}.SkyUI v5\.2-12604")
        state = {"persistent": {
            "mods": {GAME: {
                DOTTED: {"id": DOTTED, "attributes": {"version": "5.2"}},
                "SkyUI v5": {"id": "SkyUI v5"},
                "Blätter = Ж": {"id": "Blätter = Ж", "attributes": {"text": "a\u2028b = 1\nc"}},
                "No.Id": {"state": "installed"},
            }},
            "profiles": {"p": {"name": "Ä", "modState": {DOTTED: {"enabled": True, "enabledTime": 5}}}},
        }}
        output = "BROKEN LOGGING: a = 1\r\n" + "\r\n".join(
            f"{key.replace('###', '.')} = {value}" for key, value in flatten_nested_dict(state).items())
        rows = vortex_cli.parse_cli_rows(output, [("persistent", "mods", GAME), ("persistent", "profiles", "p")])
        self.assertEqual(vortex_cli.build_cli_state(rows, ["No.Id"]), state)

    def test_a_neighbour_with_a_longer_name_is_not_part_of_the_answer(self):
        rows = vortex_cli.parse_cli_rows("a.b.x = 1\na.bc.x = 2\na.b = 3", [("a", "b")])
        self.assertEqual(rows, {"a.b.x": 1, "a.b": 3})


class FakeVortex:
    """Behaves like ``Vortex.exe`` on the command line and writes into ``rows``."""

    def __init__(self, rows: dict[bytes, bytes], database: Path) -> None:
        self.rows = rows
        self.database = database
        self.calls: list[list[str]] = []
        self.documents: list[dict] = []
        self.lose_mods_for = 0  # number of merges which forget the mod records
        self.get_works = True

    def __call__(self, command, **options):
        assert options["encoding"] == "utf-8"
        arguments = command[1:]
        self.calls.append(arguments)
        output = ""
        if "--help" in arguments:
            output = "--merge --user-data --get --del"
        elif "--merge" in arguments:
            document = json.loads(Path(arguments[arguments.index("--merge") + 1]).read_text(encoding="utf-8"))
            self.documents.append(document)
            (self.database / "marker").write_text("changed by Vortex", encoding="utf-8")
            for key, value in flatten_nested_dict(document).items():
                if not (len(self.documents) <= self.lose_mods_for and key.startswith("persistent###mods")):
                    self.rows[key.encode()] = value.encode()
        else:
            option = "--get" if "--get" in arguments else "--del"
            paths = [arguments[i + 1].replace("\\.", "\0").replace(".", "###").replace("\0", ".")
                     for i, value in enumerate(arguments) if value == option]
            found = [key for key in sorted(self.rows)
                     if any(key.decode() == path or key.decode().startswith(path + "###") for path in paths)]
            if option == "--del":
                for key in found:
                    del self.rows[key]
            elif self.get_works:
                output = "\n".join(f"{key.decode().replace('###', '.')} = {self.rows[key].decode()}" for key in found)
        return SimpleNamespace(returncode=0, stdout="BROKEN LOGGING: start\n" + output, stderr="")

    def count(self, option: str) -> int:
        return sum(option in call for call in self.calls)


class CliTransferTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.mods = self.root / "mo2" / "mods"
        for name in ("Core Mod", "Patch Mod"):
            (self.mods / name).mkdir(parents=True)
            (self.mods / name / "shared.txt").write_text(name, encoding="utf-8")
        self.target = self.root / "vortex"
        self.database = self.target / "state.v2"
        self.database.mkdir(parents=True)
        for name, text in (("CURRENT", "MANIFEST-1\n"), ("MANIFEST-1", "x"), ("marker", "original")):
            (self.database / name).write_text(text, encoding="utf-8")
        self.staging = self.root / "staging"
        self.rows: dict[bytes, bytes] = {}
        for path, value in {
            "settings###interface###profilesVisible": True,
            "settings###profiles###activeProfileId": "other",
            "settings###gameMode###current": GAME,
            f"persistent###mods###{GAME}###{DOTTED}###id": DOTTED,
            "persistent###profiles###other###id": "other",
            "persistent###profiles###other###name": "Größe",
            "persistent###profiles###other###gameId": GAME,
            f"persistent###profiles###other###modState###{DOTTED}###enabled": True,
        }.items():
            self.rows[path.encode()] = json.dumps(value, ensure_ascii=False).encode()
        self.vortex = FakeVortex(self.rows, self.database)
        self.runs = 0

    def transfer(self, name="TP", *, database=True, **extra):
        self.runs += 1

        def db_factory(*_args, **_kwargs):
            if not database:
                raise VortexLevelDBError("no database package")
            return _MemoryDb(self.rows)

        with (
            patch.object(vortex_direct, "ensure_mod_managers_closed"),
            patch.object(vortex_direct, "clear_stale_vortex_leveldb_lock"),
            patch.object(vortex_direct, "resolve_vortex_user_data_folder", return_value=self.target),
            patch("mo2_vortex_bridge.vortex_files.resolve_vortex_user_data_folder", return_value=self.target),
            patch.object(vortex_direct, "_resolve_staging_folder", return_value=self.staging),
            patch.object(vortex_direct, "_validate_staging_folder_outside_vortex_installation",
                         return_value=self.staging),
            patch.object(vortex_direct, "discover_vortex_executable", return_value=self.root / "Vortex.exe"),
            patch("mo2_vortex_bridge.backup_manager.default_backup_directory",
                  return_value=self.root / f"backup{self.runs}"),
        ):
            return vortex_cli.migrate_mo2_profile_to_vortex(
                bundle_path=self.root / "unused.mvtb", source_instance=self.root / "mo2",
                target_user_data=self.target, target_profile_name=name, game_id=GAME, logger=LOGGER,
                runner=self.vortex, platform_name="nt", now_ms=1_700_000_000_000 + self.runs * 1000,
                source_mods_root=self.mods, bundle_data=(_manifest(10, 20), {}),
                include_mod_files=True, db_factory=db_factory, **extra)

    def assert_foreign_records_unchanged(self, before):
        for key, value in before.items():
            self.assertEqual(self.rows.get(key), value, key)

    def test_normal_transfer_writes_only_its_own_records_through_vortex(self):
        before = dict(self.rows)
        result = self.transfer()
        self.assertEqual(result["status"], "created")
        self.assertEqual(result["databaseFallbacks"], [])
        self.assertEqual(result["cliMergeAttempts"], 1)
        self.assertEqual(result["verificationSource"], "Vortex CLI --get")
        self.assertEqual(result["modOrderRuleEdgesVerified"], 1)
        self.assertEqual(result["profileModStatesVerified"], 2)
        document = self.vortex.documents[0]
        self.assertEqual(set(document), {"persistent"})
        self.assertEqual(set(document["persistent"]["profiles"]), {result["targetProfileId"]})
        self.assertNotIn(DOTTED, document["persistent"]["mods"][GAME])
        self.assertEqual(self.vortex.count("--del"), 0)
        self.assert_foreign_records_unchanged(before)
        self.assertFalse((self.target / "MO2_Vortex_Transfer_Temp").exists())

    def test_the_cli_method_registers_and_checks_the_tools_of_a_mod(self):
        (self.mods / "Core Mod" / "bin").mkdir()
        (self.mods / "Core Mod" / "bin" / "EasyNPC.exe").write_bytes(b"MZ")
        (self.root / "game" / "Data").mkdir(parents=True)
        prefix = f"settings###gameMode###discovered###{GAME}###"
        self.rows[f"{prefix}path".encode()] = json.dumps(str(self.root / "game")).encode()
        manifest = _manifest(10, 20)
        manifest["mods"][0]["identifiers"]["nexusModId"] = "52313"
        with patch(f"{__name__}._manifest", return_value=manifest):
            result = self.transfer()
        key = f"{prefix}tools###mmt-52313-easynpc###path"
        self.assertEqual(json.loads(self.rows[key.encode()]), str(self.root / "game/Data/bin/EasyNPC.exe"))
        self.assertEqual((result["modToolsVerified"], result["databaseFallbacks"]), (1, []))

    def test_overwrite_replaces_one_profile_and_keeps_the_others(self):
        profile_id = self.transfer()["targetProfileId"]
        stale = f"persistent###profiles###{profile_id}###modState###Old v1.0###enabled".encode()
        before = {key: value for key, value in self.rows.items() if b"###other###" in key or DOTTED.encode() in key}
        self.rows[stale] = b"true"
        result = self.transfer(overwrite_existing_profile=True)
        self.assertTrue(result["overwroteExistingProfile"])
        self.assertEqual(result["targetProfileId"], profile_id)
        self.assertNotIn(stale, self.rows)
        deleted = [call[-1] for call in self.vortex.calls if "--del" in call]
        self.assertEqual(deleted, [f"persistent.profiles.{profile_id}"])
        self.assertEqual(result["databaseFallbacks"], [])
        self.assert_foreign_records_unchanged(before)

    def test_incomplete_merge_is_repeated_before_the_database_is_touched(self):
        self.vortex.lose_mods_for = 1
        result = self.transfer()
        self.assertEqual(result["cliMergeAttempts"], 2)
        self.assertEqual(result["databaseRowsRepaired"], 0)
        self.assertEqual({use["action"] for use in result["databaseFallbacks"]}, {"read"})

    def test_database_repair_is_the_last_step_and_is_reported_with_its_reason(self):
        self.vortex.lose_mods_for = 9
        result = self.transfer()
        self.assertEqual(self.vortex.count("--merge"), 2)
        repair = [use for use in result["databaseFallbacks"] if use["action"] == "repair"]
        self.assertEqual(len(repair), 1)
        self.assertIn("mod records missing", repair[0]["reason"])
        self.assertEqual(result["databaseRowsRepaired"], repair[0]["rows"])
        self.assertIn("last resort", result["warnings"][0])
        report = next((self.root / "backup1").glob("before_mo2_transfer_*/*_report.json"))
        self.assertEqual(json.loads(report.read_text(encoding="utf-8"))["databaseFallbacks"], result["databaseFallbacks"])

    def test_unusable_get_answer_is_checked_with_a_database_copy(self):
        self.vortex.get_works = False
        result = self.transfer()
        self.assertEqual(result["verificationSource"], "state.v2 copy")
        self.assertEqual([use["action"] for use in result["databaseFallbacks"]], ["read"])
        self.assertIn("returned no state rows", result["databaseFallbacks"][0]["reason"])
        self.assertEqual(result["cliMergeAttempts"], 1)

    def test_transfer_works_without_the_database_package(self):
        before = dict(self.rows)
        result = self.transfer(database=False)
        self.assertEqual(result["databaseFallbacks"], [])
        self.assertEqual(result["verificationSource"], "Vortex CLI --get")
        self.assert_foreign_records_unchanged(before)

    def test_failed_transfer_restores_database_and_staging(self):
        self.vortex.lose_mods_for = 9
        with self.assertRaisesRegex(DirectVortexMigrationError, "mod records missing.*no database package"):
            self.transfer(database=False)
        self.assertEqual((self.database / "marker").read_text(encoding="utf-8"), "original")
        self.assertFalse(self.staging.exists(), "Vortex reports an empty unmarked staging folder as invalid")

    def test_a_new_staging_folder_gets_the_marker_of_this_vortex_instance(self):
        self.rows[b"app###instanceId"] = b'"abc-1"'
        self.transfer()
        marker = self.staging / "__vortex_staging_folder"
        self.assertEqual(json.loads(marker.read_text(encoding="utf-8")), {"instance": "abc-1", "game": GAME})

    def test_profile_management_is_enabled_only_after_approval(self):
        key = b"settings###interface###profilesVisible"
        self.rows[key] = b"false"
        with self.assertRaisesRegex(DirectVortexMigrationError, "Profile Management is disabled"):
            self.transfer()
        self.assertEqual(self.vortex.count("--merge"), 0)
        self.transfer(enable_profile_management=True)
        self.assertEqual(self.rows[key], b"true")

    def test_both_methods_reject_a_staging_folder_inside_the_source(self):
        self.staging = self.mods / "staging"
        with self.assertRaisesRegex(DirectVortexMigrationError, "must not overlap"):
            self.transfer()


class ShutdownTests(unittest.TestCase):
    def test_helper_processes_get_time_to_end_after_the_window_closed(self):
        with patch.object(vortex_cli.time, "sleep"), patch.object(
                vortex_direct, "find_running_mod_managers", side_effect=[["Vortex"], ["Vortex"], []]) as find:
            self.assertFalse(vortex_cli._vortex_keeps_running("nt"))
        self.assertEqual(find.call_count, 3)

    def test_a_vortex_which_stays_open_is_reported(self):
        with patch.object(vortex_direct, "find_running_mod_managers", return_value=["Vortex"]):
            self.assertTrue(vortex_cli._vortex_keeps_running("nt", seconds=0))


class DirectMethodTests(unittest.TestCase):
    def test_unreadable_database_stops_without_asking_vortex(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            (root / "vortex" / "state.v2").mkdir(parents=True)
            (root / "mods").mkdir()

            def never(*_args, **_kwargs):
                raise AssertionError("The direct method must not start a program")

            def broken(*_args, **_kwargs):
                raise VortexLevelDBError("damaged")

            with patch.object(vortex_direct, "ensure_mod_managers_closed"):
                with self.assertRaisesRegex(DirectVortexMigrationError, "damaged"):
                    vortex_database.migrate_mo2_profile_to_vortex_direct_db(
                        root / "unused", root, root / "vortex", "TP", GAME, LOGGER, runner=never, launcher=never,
                        platform_name="nt", source_mods_root=root / "mods", db_factory=broken)


if __name__ == "__main__":
    unittest.main()
