# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Global Vortex order rules: hidden storage choice, clean replacement, no cycles."""
from __future__ import annotations

import ast
import json
import logging
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge import vortex_database, vortex_direct
from mo2_vortex_bridge.mod_order import find_vortex_rule_cycles

GAME = "skyrimse"
LOGGER = logging.getLogger("test.vortex_order_rule_storage")
SOURCE = Path(vortex_direct.__file__).resolve().parent


def _record(ref: str, name: str, nexus_id: int) -> dict:
    return {
        "id": ref, "name": name, "version": "1.0",
        "archive": {"fileName": f"{name}-{nexus_id}-1-0.7z", "fileMD5": ref, "sizeBytes": 4},
        "identifiers": {"nexusModId": nexus_id, "nexusFileId": nexus_id * 10 + 1},
        "extensions": {"mo2": {"sourceFolderName": name}},
    }


def _manifest(core: int, patch_priority: int) -> dict:
    return {
        "source": {"manager": "mo2"}, "game": {"domain": GAME},
        "profiles": [{"name": "P", "mods": [
            {"modRef": "core", "enabled": True, "priority": core},
            {"modRef": "patch", "enabled": True, "priority": patch_priority},
        ], "settings": {}}],
        "mods": [_record("core", "Core Mod", 100), _record("patch", "Patch Mod", 200)],
        "extensions": {"transferSelection": {"profile_membership": True, "mod_rules": True, "mod_files": True}},
    }


class _MemoryDb:
    """Minimal LevelDB stand-in whose rows survive reopening."""

    def __init__(self, rows: dict[bytes, bytes]):
        self.rows = rows

    def get(self, key):
        return self.rows.get(key)

    def iterator(self, prefix=b""):
        return iter([(k, v) for k, v in sorted(self.rows.items()) if k.startswith(prefix or b"")])

    @contextmanager
    def write_batch(self):
        class Batch:
            put = staticmethod(self.rows.__setitem__)
            delete = staticmethod(lambda key: self.rows.pop(key, None))
        yield Batch

    def close(self):
        pass


class CompleteTransferTests(unittest.TestCase):
    """Run the real direct-DB writer, including its read-back verification."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.mods = self.root / "mo2" / "mods"
        for name in ("Core Mod", "Patch Mod"):
            (self.mods / name).mkdir(parents=True)
            (self.mods / name / "shared.txt").write_text(name, encoding="utf-8")
        self.target = self.root / "vortex"
        (self.target / "state.v2").mkdir(parents=True)
        self.staging = self.root / "staging"
        self.game = self.root / "game"
        self.game.mkdir()
        self.rows: dict[bytes, bytes] = {}
        self._put("settings###interface###profilesVisible", True)
        self._put(f"settings###gameMode###discovered###{GAME}###path", str(self.game))
        self._put("persistent###mods###placeholder###x", 1)
        self.runs = 0

    def _put(self, key, value):
        self.rows[key.encode()] = json.dumps(value).encode()

    def _transfer(self, core, patch_priority, name, manifest=None, **extra):
        self.runs += 1
        extra = {"include_mod_files": True, "source_mods_root": self.mods, **extra}
        with (
            patch.object(vortex_direct, "resolve_vortex_user_data_folder", return_value=self.target),
            patch("mo2_vortex_bridge.vortex_files.resolve_vortex_user_data_folder", return_value=self.target),
            patch.object(vortex_direct, "ensure_mod_managers_closed"),
            patch.object(vortex_direct, "ensure_vortex_profile_management_enabled"),
            patch.object(vortex_direct, "_resolve_vortex_game_id", return_value=GAME),
            patch.object(vortex_direct, "_resolve_staging_folder", return_value=self.staging),
            patch.object(vortex_direct, "discover_vortex_executable", return_value=self.root / "Vortex.exe"),
            patch.object(vortex_direct, "_validate_staging_folder_outside_vortex_installation", return_value=self.staging),
            patch("mo2_vortex_bridge.backup_manager.default_backup_directory",
                  return_value=self.root / f"backup{self.runs}"),
        ):
            return vortex_database.migrate_mo2_profile_to_vortex_direct_db(
                bundle_path=self.root / "unused.mvtb", source_instance=self.root / "mo2",
                target_user_data=self.target, target_profile_name=name, game_id=GAME,
                logger=LOGGER, platform_name="nt", runner=lambda *_a, **_k: None,
                now_ms=1_700_000_000_000 + self.runs * 1000,
                bundle_data=(manifest or _manifest(core, patch_priority), {}),
                db_factory=lambda *_a, **_k: _MemoryDb(self.rows), **extra,
            )

    def _state(self):
        from mo2_vortex_bridge.vortex_leveldb import parse_flat_dict
        return parse_flat_dict({k.decode(): v.decode() for k, v in self.rows.items()})["persistent"]

    def _order_rules(self):
        return {
            (owner, rule["type"], rule["reference"]["id"])
            for owner, record in self._state()["mods"][GAME].items()
            for rule in record.get("rules", []) if rule["type"] in {"before", "after"}
        }

    def test_global_rule_passes_readback_and_reversed_transfer_replaces_it(self):
        first = self._transfer(10, 20, "TP_First")
        self.assertEqual(first["status"], "created")
        self.assertEqual(first["globalOrderRulesCreated"], 1)
        self.assertEqual(first["modOrderRuleEdgesVerified"], 1)
        self.assertIn("apply globally", first["profileOrderEnforcementNotice"])
        self.assertEqual(first["profileOrderEnforcementWarning"], "")
        keys = first["report"]["modStorageKeyBySourceRef"]
        self.assertEqual(self._order_rules(), {(keys["patch"], "after", keys["core"])})

        second = self._transfer(20, 10, "TP_Second")
        self.assertEqual(self._order_rules(), {(keys["core"], "after", keys["patch"])})
        self.assertEqual(find_vortex_rule_cycles(self._state()["mods"][GAME])["global"], [])
        self.assertIn("TP_First", second["profileOrderEnforcementWarning"])

    def test_wabbajack_json_uses_the_installed_mods_and_names_the_missing_ones(self):
        from mo2_vortex_bridge.collection_gui import CollectionTransferPanel

        self._transfer(10, 20, "TP_First")
        manifest = _manifest(10, 20)
        manifest["source"]["manager"] = "wabbajack"
        manifest["profiles"][0]["manager"] = "mo2"
        manifest["profiles"][0]["mods"].append({"modRef": "absent", "enabled": True, "priority": 30})
        manifest["mods"].append(_record("absent", "Absent Mod", 300))
        for record in manifest["mods"]:
            record["version"] = "1.0.0.0"
            record["extensions"] = {"wabbajack": {"sourceFolderName": record["name"]}}
        empty = self.root / "json" / "mods"
        empty.mkdir(parents=True)
        with self.assertLogs(LOGGER, "WARNING") as logs:
            result = self._transfer(0, 0, "From JSON", manifest, include_mod_files=False, source_mods_root=empty)
        self.assertEqual(result["modsInProfile"], 2)
        texts = [record.getMessage() for record in logs.records]
        self.assertFalse([text for text in texts if "Source MO2 mod folder" in text or "version mismatch" in text])
        panel = CollectionTransferPanel.__new__(CollectionTransferPanel)
        panel._t = lambda key, **_values: {
            "import_complete_message": "{location}|{details}|{logs}",
            "import_mo2_complete_details": "{matched}/{unmatched}"}[key]
        text = panel._format_profile_result({"destination": "Vortex Profile", **result}, "LOGS")
        self.assertTrue(text.startswith("Vortex – From JSON|2/1\n- Absent Mod"), text)

    def test_archive_installer_lists_every_mod_that_vortex_does_not_have(self):
        self._transfer(10, 20, "TP_First")
        manifest = _manifest(10, 20)
        for number, ref in enumerate(("local", "remote", "unknown"), start=3):
            manifest["profiles"][0]["mods"].append({"modRef": ref, "enabled": True, "priority": number * 10})
            manifest["mods"].append(_record(ref, f"{ref} Mod", number * 100))
        manifest["mods"][-1]["identifiers"] = {}
        downloads = self.root / "downloads"
        downloads.mkdir()
        (downloads / manifest["mods"][2]["archive"]["fileName"]).write_bytes(b"data")
        del manifest["mods"][2]["archive"]["fileMD5"]
        plan = self._transfer(0, 0, "Second", manifest, include_mod_files=False, archive_file_installer=True,
                              planning_only=True, source_download_directory=downloads)["archivePreflightPlan"]
        names = {key: [item["name"] for item in items] for key, items in plan["categories"].items()}
        self.assertEqual(names, {
            "alreadyInstalled": ["Core Mod", "Patch Mod"], "archiveAvailable": ["local Mod"],
            "downloadRequired": ["remote Mod"]})
        self.assertEqual([item["name"] for item in plan["blockedManual"]], ["unknown Mod"])

    def test_globally_stored_rules_are_logged_as_information_only(self):
        with self.assertLogs(LOGGER, "INFO") as logs:
            self._transfer(10, 20, "TP_First")
        levels = {record.levelname for record in logs.records if "apply globally" in record.getMessage()}
        self.assertEqual(levels, {"INFO"})

    def test_same_transfer_twice_does_not_duplicate_rules(self):
        self._transfer(10, 20, "TP_First")
        before = self._order_rules()
        self._transfer(10, 20, "TP_Second")
        self.assertEqual(self._order_rules(), before)
        self.assertEqual(sum(
            len(record.get("rules", [])) for record in self._state()["mods"][GAME].values()
        ), 1)

    def test_rule_without_mmt_marker_is_kept_and_reported(self):
        first = self._transfer(10, 20, "TP_First")
        keys = first["report"]["modStorageKeyBySourceRef"]
        own_rule = {"type": "after", "reference": {"id": keys["core"]}}
        self._put(f"persistent###mods###{GAME}###{keys['patch']}###rules", [own_rule])

        second = self._transfer(20, 10, "TP_Second")
        self.assertEqual(self._state()["mods"][GAME][keys["patch"]]["rules"], [own_rule])
        self.assertEqual(self._order_rules(), {(keys["patch"], "after", keys["core"])})
        self.assertEqual(second["globalOrderRulesCreated"], 0)
        self.assertIn("were not written", second["profileOrderEnforcementWarning"])

    def test_profile_storage_leaves_global_rules_empty(self):
        result = self._transfer(10, 20, "TP_First", order_rule_storage="profile")
        self.assertEqual(self._order_rules(), set())
        rules = self._state()["profiles"][result["targetProfileId"]]["features"][
            "mmtProfileRelationships"]["profileTransfers"][f"transfer-{result['targetProfileId']}"]["rules"]
        self.assertEqual([rule["type"] for rule in rules], ["after"])
        self.assertIn("NOT enforced", result["profileOrderEnforcementWarning"])


class ReplaceGlobalOrderRulesTests(unittest.TestCase):
    def _run(self, relationships, mods, profiles, evaluated):
        from mo2_vortex_bridge.vortex_order_rules import replace_global_order_rules
        patch_mods: dict = {}
        result = replace_global_order_rules(
            [{"type": "after", "sourceModRef": winner, "targetModRef": loser} for winner, loser in relationships],
            patch_mods, mods, profiles, "new", GAME, set(evaluated), LOGGER,
        )
        return result, patch_mods

    @staticmethod
    def _profile(*mods, game=GAME):
        return {"name": "N", "gameId": game, "modState": {mod: {"enabled": True} for mod in mods}}

    @staticmethod
    def _mmt(target):
        return {"type": "after", "reference": {"id": target}, "extra": {"mmtOrigin": "mo2-profile-transfer"}}

    def test_rule_is_skipped_when_a_chain_would_block_another_profile(self):
        # Own rules: a after x, x after b. Mod x is enabled only in the other profile.
        mods = {
            "a": {"rules": [{"type": "after", "reference": {"id": "x"}}]},
            "x": {"rules": [{"type": "after", "reference": {"id": "b"}}]},
            "b": {"rules": []},
        }
        profiles = {"new": self._profile("a", "b"), "other": self._profile("a", "b", "x")}
        result, patch_mods = self._run([("b", "a")], mods, profiles, ["a", "b"])
        self.assertEqual(result["created"], 0)
        self.assertEqual(result["skippedConflicts"][0]["profileIds"], ["other"])
        self.assertEqual(patch_mods, {})

    def test_profiles_of_other_games_do_not_block_a_rule(self):
        mods = {
            "a": {"rules": [{"type": "after", "reference": {"id": "x"}}]},
            "x": {"rules": [{"type": "after", "reference": {"id": "b"}}]},
            "b": {},
        }
        profiles = {"new": self._profile("a", "b"), "other": self._profile("a", "b", "x", game="fallout4")}
        result, _patch = self._run([("b", "a")], mods, profiles, ["a", "b"])
        self.assertEqual(result["created"], 1)

    def test_only_reevaluated_mmt_rules_are_removed(self):
        mods = {
            "a": {"attributes": {"modName": "A"}, "rules": [
                self._mmt("b"), self._mmt("outside"), {"type": "requires", "reference": {"id": "b"}},
            ]},
            "b": {}, "outside": {},
        }
        result, patch_mods = self._run([], mods, {"new": self._profile("a", "b")}, ["a", "b"])
        self.assertEqual(result["replaced"], 1)
        self.assertEqual(patch_mods["a"]["rules"], [
            self._mmt("outside"), {"type": "requires", "reference": {"id": "b"}},
        ])
        self.assertEqual(patch_mods["a"]["attributes"], {"modName": "A"})
        self.assertEqual(len(mods["a"]["rules"]), 3, "the loaded target state must stay unchanged")

    def test_existing_cycle_of_user_rules_is_reported(self):
        mods = {
            "a": {"rules": [{"type": "after", "reference": {"id": "b"}}]},
            "b": {"rules": [{"type": "after", "reference": {"id": "a"}}]},
        }
        result, _patch = self._run([], mods, {"new": self._profile("a", "b")}, ["a", "b"])
        self.assertEqual(result["remainingCycles"], [["a", "b"]])


class HiddenStorageChoiceTests(unittest.TestCase):
    def test_hidden_choice_always_resolves_to_global(self):
        from mo2_vortex_bridge import vortex_order_rules as rules
        self.assertFalse(rules.ORDER_RULE_STORAGE_CHOICE_VISIBLE)
        for value in ("global", "profile", "", None, "anything"):
            self.assertEqual(rules.effective_order_rule_storage(value), "global")
        with patch.object(rules, "ORDER_RULE_STORAGE_CHOICE_VISIBLE", True):
            self.assertEqual(rules.effective_order_rule_storage("profile"), "profile")
            self.assertEqual(rules.effective_order_rule_storage("anything"), "global")

    def test_every_vortex_writer_call_receives_the_effective_choice(self):
        tree = ast.parse((SOURCE / "transfer_gui.py").read_text(encoding="utf-8"))
        calls = [
            node for node in ast.walk(tree) if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name) and node.func.id.startswith("migrate_mo2_profile_to_vortex")
        ]
        self.assertEqual(len(calls), 3)
        for call in calls:
            self.assertIn("order_rule_storage", {keyword.arg for keyword in call.keywords})

    def test_widget_exists_but_is_shown_only_when_enabled(self):
        import tkinter as tk
        from tkinter import ttk
        from mo2_vortex_bridge import transfer_gui
        try:
            window = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"Tk is unavailable: {exc}")
        self.addCleanup(window.destroy)
        window.withdraw()
        page_class = next(
            value for value in vars(transfer_gui).values()
            if isinstance(value, type) and "_build_order_rule_storage_choice" in vars(value)
        )

        class Page:
            order_rule_storage_var = tk.StringVar(window, value="global")
            _t = staticmethod(lambda key: key)
            _track_text = staticmethod(lambda widget, _key: widget)

        for visible in (False, True):
            with self.subTest(visible=visible), \
                    patch.object(transfer_gui, "ORDER_RULE_STORAGE_CHOICE_VISIBLE", visible):
                page = Page()
                page_class._build_order_rule_storage_choice(page, ttk.Frame(window), 3)
                self.assertEqual(len(page.order_rule_storage_radios), 2)
                self.assertEqual(page.order_rule_storage_frame.winfo_manager(), "grid" if visible else "")


if __name__ == "__main__":
    unittest.main()
