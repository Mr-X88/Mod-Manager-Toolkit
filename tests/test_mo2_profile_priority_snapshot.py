# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.backup_manager import _backup_path_selected
from mo2_vortex_bridge.profile_data import (
    MO2_PRIORITY_MEMBER,
    MO2_PRIORITY_RELATIVE_PATH,
    _build_mo2_priority_snapshot,
    capture_mo2_profile_payload,
    capture_vortex_profile_payload,
    read_mo2_priority_snapshot,
    validate_profile_payload_members,
    write_profile_payload_to_mo2,
    write_profile_payload_to_vortex,
)
from mo2_vortex_bridge.transfer import (inspect_mo2_instance, clone_mo2_profile, _preserved_mo2_priority_for_vortex_record,
                                       _apply_preserved_mo2_priority_order, _manifest_and_members,
                                       _build_vortex_requires_modlist_entries,
                                       _collect_mo2_dlc_cc_entries, _append_dlc_cc_separator,
                                       _cleanup_unused_vortex_requirement_separators,
                                       _cleanup_all_mo2_separators,
                                       _priority_snapshot_game_matches)
from mo2_vortex_bridge.companion import export_mo2
from mo2_vortex_bridge.selection import apply_manifest_selection
from mo2_vortex_bridge.vortex_direct import (
    _apply_mo2_priority_conflict_rule,
    _build_mo2_overwrite_analysis,
    _mod_attributes,
    _merge_selected_vortex_metadata,
)
from mo2_vortex_bridge.vortex_files import _safe_vortex_mod_attributes

LOGGER = logging.getLogger("test.mo2-priority-snapshot")


class Mo2PrioritySnapshotTests(unittest.TestCase):
    def _profile(self, root: Path, name: str = "Source") -> Path:
        profile = root / "profiles" / name
        profile.mkdir(parents=True)
        (profile / "settings.ini").write_text("[General]\nLocalSaves=false\nLocalSettings=false\n", encoding="utf-8")
        (profile / "modlist.txt").write_text(
            "# native MO2 order\n+High Priority Mod\n+Utilities_separator\n-Low Priority Mod\n+Another Mod\n*Creation Club: cc-example\n",
            encoding="utf-8",
        )
        return profile

    def test_priority_snapshot_game_validation_accepts_domain_and_vortex_id_aliases(self):
        self.assertTrue(_priority_snapshot_game_matches("skyrimspecialedition", "skyrimse"))
        self.assertTrue(_priority_snapshot_game_matches("skyrimse", "skyrimspecialedition"))
        self.assertTrue(_priority_snapshot_game_matches("Skyrim Special Edition", "skyrimse"))
        self.assertFalse(_priority_snapshot_game_matches("skyrimse", "fallout4"))
        self.assertFalse(_priority_snapshot_game_matches("", "skyrimse"))
        self.assertTrue(_priority_snapshot_game_matches("somefuturegame", "somefuturegame"))

    def test_snapshot_records_modlist_order_activation_and_separator(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = self._profile(Path(temp))
            payload, snapshot = _build_mo2_priority_snapshot(profile, "skyrimspecialedition", LOGGER)
            parsed = read_mo2_priority_snapshot(payload)
            self.assertIsNotNone(parsed)
            self.assertEqual(snapshot["snapshotId"], parsed["snapshotId"])
            self.assertEqual([entry["name"] for entry in parsed["entries"]], [
                "High Priority Mod", "Utilities_separator", "Low Priority Mod", "Another Mod",
                "Creation Club: cc-example",
            ])
            self.assertEqual([entry["marker"] for entry in parsed["entries"]], ["+", "+", "-", "+", "*"])
            self.assertEqual([entry["enabled"] for entry in parsed["entries"]], [True, True, False, True, False])
            self.assertEqual(parsed["entries"][1]["kind"], "separator")
            self.assertEqual(parsed["entries"][4]["kind"], "foreign")
            self.assertEqual([entry["sourceOrderIndex"] for entry in parsed["entries"]], [0, 1, 2, 3, 4])
            self.assertEqual([entry["paneOrderIndex"] for entry in parsed["entries"]], [4, 3, 2, 1, 0])
            self.assertEqual(parsed["schemaVersion"], 2)
            self.assertEqual(parsed["orderSemantics"], "mo2_modlist_file_order_reversed_from_left_pane")

    def test_snapshot_removes_only_activation_marker_and_keeps_name_prefixes(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = self._profile(Path(temp))
            (profile / "modlist.txt").write_text(
                "+(Body) 01b) HIMBO - Core (Nude Body with SOS or TNG)\n"
                "+(Ostim addon) OSED Enhanced Moan LipSync\n"
                "++A mod folder whose actual name starts with a plus\n",
                encoding="utf-8",
            )
            payload, _snapshot = _build_mo2_priority_snapshot(profile, "skyrimspecialedition", LOGGER)
            parsed = read_mo2_priority_snapshot(payload)
            self.assertEqual(
                [entry["name"] for entry in parsed["entries"]],
                ["(Body) 01b) HIMBO - Core (Nude Body with SOS or TNG)",
                 "(Ostim addon) OSED Enhanced Moan LipSync",
                 "+A mod folder whose actual name starts with a plus"],
            )

    def test_vortex_requires_levels_create_native_mo2_separator_entries(self):
        with tempfile.TemporaryDirectory() as temp:
            mods_dir = Path(temp) / "mods"
            mods_dir.mkdir()
            matched = [
                {"modRef": "foundation", "targetName": "Foundation", "enabled": True},
                {"modRef": "middle", "targetName": "Middle", "enabled": True},
                {"modRef": "top", "targetName": "Top", "enabled": False},
                {"modRef": "unrelated", "targetName": "Unrelated", "enabled": True},
            ]
            details = {"requiresLevelByRef": {"foundation": 1, "middle": 2, "top": 3}}

            lines, separators, created = _build_vortex_requires_modlist_entries(
                matched, details, mods_dir,
            )

            self.assertEqual(lines, [
                "+Unrelated",
                "+Vortex Requires - Mods ohne requires_separator",
                "-Top",
                "+Ebene 3_separator",
                "+Middle",
                "+Ebene 2_separator",
                "+Foundation",
                "+Ebene 1 (Grundlagen)_separator",
            ])
            self.assertEqual([item["label"] for item in separators], [
                "Ebene 1 (Grundlagen)", "Ebene 2", "Ebene 3", "Vortex Requires - Mods ohne requires",
            ])
            self.assertEqual([item["level"] for item in separators], [1, 2, 3, None])
            self.assertEqual(len(created), 4)
            self.assertTrue(all(path.is_dir() for path in created))



    def test_vortex_requirement_block_numbers_restart_for_each_level(self):
        with tempfile.TemporaryDirectory() as temp:
            mods_dir = Path(temp) / "mods"
            mods_dir.mkdir()
            matched = [
                {"modRef": "a4", "targetName": "Level Four A", "enabled": True},
                {"modRef": "a3", "targetName": "Level Three A", "enabled": True},
                {"modRef": "b4", "targetName": "Level Four B", "enabled": True},
                {"modRef": "b3", "targetName": "Level Three B", "enabled": True},
            ]
            details = {"requiresLevelByRef": {"a4": 4, "a3": 3, "b4": 4, "b3": 3}}

            lines, separators, created = _build_vortex_requires_modlist_entries(
                matched, details, mods_dir,
            )

            self.assertEqual([item["label"] for item in separators], ["Ebene 3", "Ebene 4"])
            self.assertEqual([item["level"] for item in separators], [3, 4])
            self.assertEqual([item["modCount"] for item in separators], [2, 2])
            self.assertEqual([item["modRef"] for item in matched], ["a3", "b3", "a4", "b4"])
            self.assertEqual(len(created), 2)
            self.assertNotIn("Vortex-Regel-Block", "\n".join(lines))

    def test_vortex_level_heads_without_rule_block_metadata_stay_single_groups(self):
        with tempfile.TemporaryDirectory() as temp:
            mods_dir = Path(temp) / "mods"
            mods_dir.mkdir()
            matched = []
            levels = {}
            for index in range(1, 9):
                level_one_ref = f"level1-{index}"
                level_two_ref = f"level2-{index}"
                matched.append({"modRef": level_one_ref, "targetName": f"Level 1 Mod {index}", "enabled": True})
                matched.append({"modRef": level_two_ref, "targetName": f"Level 2 Mod {index}", "enabled": True})
                levels[level_one_ref] = 1
                levels[level_two_ref] = 2

            _lines, separators, _created = _build_vortex_requires_modlist_entries(
                matched, {"requiresLevelByRef": levels}, mods_dir,
            )

            self.assertEqual([item["label"] for item in separators], ["Ebene 1 (Grundlagen)", "Ebene 2"])
            self.assertEqual([item["level"] for item in separators], [1, 2])
            self.assertEqual([item["modCount"] for item in separators], [8, 8])
            self.assertEqual([item["modRef"] for item in matched], [
                *(f"level1-{index}" for index in range(1, 9)),
                *(f"level2-{index}" for index in range(1, 9)),
            ])

    def test_vortex_requirement_writer_preserves_sorter_block_ids_after_level_grouping(self):
        with tempfile.TemporaryDirectory() as temp:
            mods_dir = Path(temp) / "mods"
            mods_dir.mkdir()
            matched = [
                {"modRef": "a1", "targetName": "Level 1 A", "enabled": True},
                {"modRef": "a2", "targetName": "Level 1 B", "enabled": True},
                {"modRef": "b1", "targetName": "Level 1 C", "enabled": True},
                {"modRef": "c1", "targetName": "Level 2 A", "enabled": True},
                {"modRef": "c2", "targetName": "Level 2 B", "enabled": True},
            ]
            details = {
                "requiresLevelByRef": {"a1": 1, "a2": 1, "b1": 1, "c1": 2, "c2": 2},
                "requiresLevelBlockByRef": {"a1": 1, "a2": 1, "b1": 2, "c1": 1, "c2": 2},
            }
            lines, separators, created = _build_vortex_requires_modlist_entries(
                matched, details, mods_dir,
            )
            self.assertEqual([item["label"] for item in separators], [
                "Vortex Requires - Ebene 1 (Vortex-Regel-Block 1)",
                "Vortex Requires - Ebene 1 (Vortex-Regel-Block 2)",
                "Vortex Requires - Ebene 2 (Vortex-Regel-Block 1)",
                "Vortex Requires - Ebene 2 (Vortex-Regel-Block 2)",
            ])
            self.assertEqual([item["modCount"] for item in separators], [2, 1, 1, 1])
            self.assertEqual([item["modRef"] for item in matched], ["a1", "a2", "b1", "c1", "c2"])
            self.assertTrue(all(line.startswith("+") for line in lines if line.endswith("_separator")))
            self.assertEqual(len(created), 4)

    def test_writer_uses_effective_level_for_cross_level_after_rule_successor(self):
        with tempfile.TemporaryDirectory() as temp:
            mods_dir = Path(temp) / "mods"
            mods_dir.mkdir()
            matched = [
                {"modRef": "root", "targetName": "Root", "enabled": True},
                {"modRef": "middle", "targetName": "Middle", "enabled": True},
                {"modRef": "level3-base", "targetName": "Level 3 Base", "enabled": True},
                {"modRef": "level3-block1", "targetName": "Level 3 Block 1 Mod", "enabled": True},
                {"modRef": "level2-after", "targetName": "Level 2 Mod After Level 3", "enabled": True},
            ]
            details = {
                # Native dependency levels are retained for diagnostics.
                "requiresLevelByRef": {
                    "root": 1, "middle": 2, "level3-base": 3,
                    "level3-block1": 3, "level2-after": 2,
                },
                # The cross-level after chain pulls the level-2 mod into
                # level 3, after the existing Block 1 successor.
                "requiresDisplayLevelByRef": {
                    "root": 1, "middle": 2, "level3-base": 3,
                    "level3-block1": 3, "level2-after": 3,
                },
                "requiresLevelBlockByRef": {
                    "level3-block1": 1, "level2-after": 2,
                },
                "requiresLevelGroupOrderByRef": {
                    "root": 0, "middle": 1, "level3-base": 2,
                    "level3-block1": 3, "level2-after": 4,
                },
            }

            _lines, separators, _created = _build_vortex_requires_modlist_entries(
                matched, details, mods_dir,
            )

            self.assertEqual([item["label"] for item in separators], [
                "Ebene 1 (Grundlagen)",
                "Ebene 2",
                "Ebene 3",
                "Vortex Requires - Ebene 3 (Vortex-Regel-Block 1)",
                "Vortex Requires - Ebene 3 (Vortex-Regel-Block 2)",
            ])
            self.assertEqual([item["modRef"] for item in matched], [
                "root", "middle", "level3-base", "level3-block1", "level2-after",
            ])

    def test_writer_adds_rule_block_suffixes_to_mods_without_requires_when_needed(self):
        with tempfile.TemporaryDirectory() as temp:
            mods_dir = Path(temp) / "mods"
            mods_dir.mkdir()
            matched = [
                {"modRef": "a", "targetName": "No-Req A", "enabled": True},
                {"modRef": "c", "targetName": "No-Req C", "enabled": True},
                {"modRef": "d", "targetName": "No-Req D", "enabled": True},
                {"modRef": "b", "targetName": "No-Req B", "enabled": True},
                {"modRef": "e", "targetName": "No-Req E", "enabled": True},
                {"modRef": "f", "targetName": "No-Req F", "enabled": True},
            ]
            details = {
                "requiresNoRequirementBlockByRef": {"b": 1, "e": 1, "f": 2},
                "requiresLevelGroupOrderByRef": {
                    "a": 0, "c": 0, "d": 0, "b": 1, "e": 1, "f": 2,
                },
            }

            _lines, separators, _created = _build_vortex_requires_modlist_entries(
                matched, details, mods_dir,
            )

            self.assertEqual([item["label"] for item in separators], [
                "Vortex Requires - Mods ohne requires",
                "Vortex Requires - Mods ohne requires (Vortex-Regel-Block 1)",
                "Vortex Requires - Mods ohne requires (Vortex-Regel-Block 2)",
            ])
            self.assertEqual([item["modCount"] for item in separators], [3, 2, 1])
            self.assertEqual([item["modRef"] for item in matched], [
                "a", "c", "d", "b", "e", "f",
            ])

    def test_empty_requirement_input_creates_no_empty_level_separators(self):
        with tempfile.TemporaryDirectory() as temp:
            mods_dir = Path(temp) / "mods"
            mods_dir.mkdir()

            lines, separators, created = _build_vortex_requires_modlist_entries(
                [], {"requiresLevelByRef": {"orphan": 7}}, mods_dir,
            )

            self.assertEqual(lines, [])
            self.assertEqual(separators, [])
            self.assertEqual(created, [])
            self.assertEqual(list(mods_dir.iterdir()), [])

    def test_dlc_cc_separator_is_written_above_foreign_rows_in_mo2_pane(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            profiles = root / "profiles"
            profile_a = profiles / "Default"
            profile_b = profiles / "Other"
            mods_dir = root / "mods"
            profile_a.mkdir(parents=True)
            profile_b.mkdir(parents=True)
            mods_dir.mkdir()
            (profile_a / "modlist.txt").write_text(
                "# profile A\n*Creation Club: cc-resource\n*DLC: Dawnguard\n+Mod A\n",
                encoding="utf-8",
            )
            (profile_b / "modlist.txt").write_text(
                "*Creation Club: cc-resource\n*DLC: Dragonborn\n*DLC: HearthFires\n",
                encoding="utf-8",
            )

            foreign_rows = _collect_mo2_dlc_cc_entries(profiles)
            self.assertEqual(foreign_rows, [
                "*Creation Club: cc-resource", "*DLC: Dawnguard",
                "*DLC: Dragonborn", "*DLC: HearthFires",
            ])
            lines = ["# header", "+Example Mod"]
            created: list[Path] = []
            details = _append_dlc_cc_separator(lines, foreign_rows, mods_dir, created)

            self.assertEqual(lines[-5:], [
                "*Creation Club: cc-resource", "*DLC: Dawnguard",
                "*DLC: Dragonborn", "*DLC: HearthFires",
                "+DLCs and CC_separator",
            ])
            self.assertEqual(details["label"], "DLCs and CC")
            self.assertEqual(details["entryCount"], 4)
            self.assertTrue((mods_dir / "DLCs and CC_separator").is_dir())
            self.assertEqual(created, [mods_dir / "DLCs and CC_separator"])

    def test_dlc_cc_rows_are_preserved_without_creating_separator_when_disabled(self):
        with tempfile.TemporaryDirectory() as temp:
            mods_dir = Path(temp) / "mods"
            mods_dir.mkdir()
            foreign_rows = ["*Creation Club: cc-resource", "*DLC: Dawnguard"]
            lines = ["# header", "+Example Mod"]
            created: list[Path] = []

            details = _append_dlc_cc_separator(
                lines, foreign_rows, mods_dir, created, create_separator=False,
            )

            self.assertEqual(lines, ["# header", "+Example Mod", *foreign_rows])
            self.assertEqual(details["label"], "DLCs and CC")
            self.assertEqual(details["entryCount"], 2)
            self.assertIsNone(details["folderName"])
            self.assertFalse(details["separatorCreated"])
            self.assertEqual(created, [])
            self.assertEqual(list(mods_dir.iterdir()), [])

    def test_unused_empty_requirement_separators_are_migrated_from_all_profiles(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods_dir = root / "mods"
            profiles_dir = root / "profiles"
            other_profile = profiles_dir / "Other"
            current_profile = profiles_dir / "Current"
            mods_dir.mkdir()
            other_profile.mkdir(parents=True)
            current_profile.mkdir()

            removable = mods_dir / "Vortex Requires - Ebene 4 (Vortex-Regel-Block 7)_separator"
            removable.mkdir()
            (removable / "meta.ini").write_text("[General]\n", encoding="utf-8")
            renamed_heading = mods_dir / "Ebene 1 (Grundlagen)_separator"
            renamed_heading.mkdir()
            (renamed_heading / "meta.ini").write_text("[General]\n", encoding="utf-8")
            referenced = mods_dir / "Vortex Requires - Ebene 2 (Vortex-Regel-Block 9)_separator"
            referenced.mkdir()
            (referenced / "meta.ini").write_text("[General]\n", encoding="utf-8")
            nonempty = mods_dir / "Vortex Requires - Ebene 5 (Vortex-Regel-Block 4)_separator"
            nonempty.mkdir()
            (nonempty / "keep.txt").write_text("user data", encoding="utf-8")
            active = mods_dir / "Vortex Requires - Ebene 4 (Vortex-Regel-Block 1)_separator"
            active.mkdir()
            (other_profile / "modlist.txt").write_text(
                "+Vortex Requires - Ebene 2 (Vortex-Regel-Block 9)_separator\n"
                "+Vortex Requires - Ebene 4 (Vortex-Regel-Block 7)_separator\n",
                encoding="utf-8",
            )
            (current_profile / "modlist.txt").write_text(
                "+Vortex Requires - Ebene 4 (Vortex-Regel-Block 1)_separator\n"
                "-Ebene 1 (Grundlagen)_separator\n",
                encoding="utf-8",
            )

            result = _cleanup_unused_vortex_requirement_separators(
                mods_dir, profiles_dir,
                active_separator_names={active.name},
                exclude_profile=current_profile,
            )

            self.assertEqual(set(result["removed"]), {removable.name, renamed_heading.name, referenced.name})
            self.assertFalse(removable.exists())
            self.assertFalse(renamed_heading.exists())
            self.assertFalse(referenced.exists())
            self.assertIn(nonempty.name, result["preservedNonEmpty"])
            self.assertTrue((nonempty / "keep.txt").is_file())
            self.assertTrue(active.exists())
            other_text = (other_profile / "modlist.txt").read_text(encoding="utf-8")
            current_text = (current_profile / "modlist.txt").read_text(encoding="utf-8")
            self.assertNotIn("Vortex-Regel-Block 7", other_text)
            self.assertNotIn("Vortex-Regel-Block 9", other_text)
            self.assertNotIn("Ebene 1 (Grundlagen)", current_text)
            self.assertIn(active.name, current_text)
            self.assertTrue((other_profile / "modlist.txt.mvtb-separator-cleanup.bak").is_file())
            self.assertTrue((current_profile / "modlist.txt.mvtb-separator-cleanup.bak").is_file())
            self.assertEqual(len(result["profileRowsRemoved"]), 2)

    def test_clean_all_mo2_separators_removes_every_native_separator_and_backs_up_all_profiles(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "MO2"
            mods_dir = root / "mods"
            profiles_dir = root / "profiles"
            mods_dir.mkdir(parents=True)
            profile_a = profiles_dir / "Profile A"
            profile_b = profiles_dir / "Profile B"
            profile_a.mkdir(parents=True)
            profile_b.mkdir(parents=True)

            custom_separator = mods_dir / "My Custom Separator_separator"
            custom_separator.mkdir()
            (custom_separator / "meta.ini").write_text("[General]\nnotes=custom\n", encoding="utf-8")
            (custom_separator / "user-data.txt").write_text("preserve me", encoding="utf-8")
            dlc_separator = mods_dir / "DLCs and CC_separator"
            dlc_separator.mkdir()
            (dlc_separator / "meta.ini").write_text("[General]\n", encoding="utf-8")
            bridge_separator = mods_dir / "Vortex Requires - Ebene 2_separator"
            bridge_separator.mkdir()
            (bridge_separator / "meta.ini").write_text("[General]\n", encoding="utf-8")
            ordinary_mod = mods_dir / "Ordinary Mod"
            ordinary_mod.mkdir()
            (ordinary_mod / "meta.ini").write_text("[General]\n", encoding="utf-8")

            original_a = (
                "# MO2 modlist\n"
                "+Ordinary Mod\n"
                "+My Custom Separator_separator\n"
                "-DLCs and CC_separator\n"
                "+Vortex Requires - Ebene 2_separator\n"
                "+Stale separator row_separator\n"
                "*Creation Club: cc-resource\n"
                "*DLC: Dawnguard\n"
            )
            original_b = (
                "+Vortex Requires - Ebene 2_separator\n"
                "-My Custom Separator_separator\n"
                "*Creation Club: cc-resource\n"
                "+Ordinary Mod\n"
            )
            (profile_a / "modlist.txt").write_text(original_a, encoding="utf-8")
            (profile_b / "modlist.txt").write_text(original_b, encoding="utf-8")

            result = _cleanup_all_mo2_separators(mods_dir, profiles_dir)

            self.assertEqual(set(result["removed"]), {
                "My Custom Separator_separator", "DLCs and CC_separator",
                "Vortex Requires - Ebene 2_separator",
            })
            self.assertFalse(custom_separator.exists())
            self.assertFalse(dlc_separator.exists())
            self.assertFalse(bridge_separator.exists())
            self.assertTrue((mods_dir / "Ordinary Mod").is_dir())
            backup_root = Path(result["backupDirectory"])
            self.assertTrue((backup_root / "separator_folders" / "My Custom Separator_separator" / "user-data.txt").is_file())
            self.assertEqual(
                (backup_root / "separator_folders" / "My Custom Separator_separator" / "user-data.txt").read_text(encoding="utf-8"),
                "preserve me",
            )
            self.assertEqual(
                (backup_root / "profiles" / "Profile A" / "modlist.txt").read_text(encoding="utf-8"),
                original_a,
            )
            self.assertEqual(
                (backup_root / "profiles" / "Profile B" / "modlist.txt").read_text(encoding="utf-8"),
                original_b,
            )
            cleaned_a = (profile_a / "modlist.txt").read_text(encoding="utf-8")
            cleaned_b = (profile_b / "modlist.txt").read_text(encoding="utf-8")
            self.assertEqual(cleaned_a, (
                "# MO2 modlist\n"
                "+Ordinary Mod\n"
                "*Creation Club: cc-resource\n"
                "*DLC: Dawnguard\n"
            ))
            self.assertEqual(cleaned_b, (
                "*Creation Club: cc-resource\n"
                "+Ordinary Mod\n"
            ))
            self.assertEqual(len(result["profileRowsRemoved"]), 2)
            self.assertEqual(result["profileRewriteErrors"], [])
            self.assertEqual(result["folderErrors"], [])

    def test_requires_separator_option_off_keeps_same_priority_order_without_separator_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            mods_dir = Path(temp) / "mods"
            mods_dir.mkdir()
            matched = [
                {"modRef": "foundation", "targetName": "Foundation", "enabled": True},
                {"modRef": "middle", "targetName": "Middle", "enabled": True},
                {"modRef": "top", "targetName": "Top", "enabled": False},
                {"modRef": "unrelated", "targetName": "Unrelated", "enabled": True},
            ]
            details = {"requiresLevelByRef": {"foundation": 1, "middle": 2, "top": 3}}

            with_separators, _separator_details, _created = _build_vortex_requires_modlist_entries(
                matched, details, mods_dir, create_separators=True,
            )
            without_separators, separator_details, created = _build_vortex_requires_modlist_entries(
                matched, details, mods_dir, create_separators=False,
            )

            self.assertEqual(
                without_separators,
                [line for line in with_separators if not line.endswith("_separator")],
            )
            self.assertEqual(without_separators, ["+Unrelated", "-Top", "+Middle", "+Foundation"])
            self.assertEqual(separator_details, [])
            self.assertEqual(created, [])
            # The disabled path must not create any additional separator folders.
            self.assertEqual(
                {path.name for path in mods_dir.iterdir()},
                {line[1:] for line in with_separators if line.endswith("_separator")},
            )

    def test_selection_text_off_is_parsed_as_false_for_separator_option(self):
        from mo2_vortex_bridge.selection import normalize_selection

        for value in (False, "off", "false", "0", "unchecked", "disabled"):
            with self.subTest(value=value):
                self.assertFalse(normalize_selection({"requires_separators": value})["requires_separators"])
        for value in (True, "on", "true", "1", "checked", "enabled"):
            with self.subTest(value=value):
                self.assertTrue(normalize_selection({"requires_separators": value})["requires_separators"])

    def test_inspect_mo2_instance_distinguishes_native_separators_from_foreign_entries(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "MO2"
            mods = root / "mods"
            profile = root / "profiles" / "Default"
            mods.mkdir(parents=True)
            profile.mkdir(parents=True)
            (mods / "Real Mod").mkdir()
            (mods / "Vortex Requires - Ebene 1_separator").mkdir()
            (profile / "modlist.txt").write_text(
                "+Real Mod\n+Vortex Requires - Ebene 1_separator\n*Creation Club: cc-example\n",
                encoding="utf-8",
            )
            result = inspect_mo2_instance(root, LOGGER)
            self.assertEqual(result["modCount"], 1)
            self.assertEqual(result["profiles"][0]["activeModCount"], 1)
            self.assertEqual(result["profiles"][0]["totalModCount"], 1)
            self.assertEqual(result["profiles"][0]["separatorCount"], 1)
            self.assertEqual(result["profiles"][0]["foreignEntryCount"], 1)

    def test_snapshot_rejects_tampered_order_or_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = self._profile(Path(temp))
            payload, snapshot = _build_mo2_priority_snapshot(profile, "skyrimspecialedition", LOGGER)
            import json
            value = json.loads(payload)
            value["entries"][0]["sourceOrderIndex"] = 4
            self.assertIsNone(read_mo2_priority_snapshot(json.dumps(value).encode()))
            value = json.loads(payload)
            value["entries"][0]["paneOrderIndex"] = 0
            self.assertIsNone(read_mo2_priority_snapshot(json.dumps(value).encode()))
            value = json.loads(payload)
            value["orderSemantics"] = "unknown_order"
            self.assertIsNone(read_mo2_priority_snapshot(json.dumps(value).encode()))
            value = json.loads(payload)
            value["sourceProfile"] = "another profile"
            self.assertIsNone(read_mo2_priority_snapshot(json.dumps(value).encode()))

    def test_mo2_capture_and_validate_includes_priority_sidecar(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = self._profile(Path(temp))
            metadata, files = capture_mo2_profile_payload(
                profile, "skyrimspecialedition",
                {"profile_membership": True, "plugin_order": False, "save_games": False, "game_settings": False},
                LOGGER,
            )
            self.assertIn(MO2_PRIORITY_MEMBER, files)
            self.assertEqual(metadata["mo2PriorityFiles"], [MO2_PRIORITY_MEMBER])
            persisted = profile / Path(*MO2_PRIORITY_RELATIVE_PATH.parts)
            self.assertTrue(persisted.is_file(), "MO2 source profile should retain its priority snapshot for later backups")
            self.assertEqual(read_mo2_priority_snapshot(persisted.read_bytes())["snapshotId"], metadata["mo2PrioritySnapshotId"])
            profile_record = {"extensions": {"transferBridge": {"profileData": metadata}}}
            validated = validate_profile_payload_members(profile_record, files, {"profile_membership": True, "plugin_order": False, "save_games": False, "game_settings": False})
            self.assertEqual(len(validated["mo2_priority"]), 1)

    def test_mo2_writer_persists_priority_sidecar_and_vortex_capture_reads_it(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self._profile(root / "source")
            metadata, files = capture_mo2_profile_payload(
                source, "skyrimspecialedition",
                {"profile_membership": True, "plugin_order": False, "save_games": False, "game_settings": False},
                LOGGER,
            )
            target_mo2 = root / "target-mo2-profile"
            target_mo2.mkdir()
            profile_record = {"manager": "mo2", "extensions": {"transferBridge": {"profileData": metadata}}}
            stats = write_profile_payload_to_mo2(
                target_mo2, profile_record, files,
                {"profile_membership": True, "plugin_order": False, "save_games": False, "game_settings": False},
                LOGGER, source_manager="mo2",
            )
            stored = target_mo2 / Path(*MO2_PRIORITY_RELATIVE_PATH.parts)
            self.assertTrue(stored.is_file())
            self.assertEqual(read_mo2_priority_snapshot(stored.read_bytes())["snapshotId"], metadata["mo2PrioritySnapshotId"])
            self.assertEqual(stats["mo2PrioritySnapshotWritten"], 1)

            user_data = root / "vortex-user-data"
            vortex_profile = user_data / "skyrimspecialedition" / "profiles" / "profile-123"
            vortex_profile.mkdir(parents=True)
            vortex_stats = write_profile_payload_to_vortex(
                user_data, "skyrimspecialedition", "Skyrim Special Edition", "profile-123",
                vortex_profile, profile_record, files,
                {"profile_membership": True, "plugin_order": False, "save_games": False, "game_settings": False},
                LOGGER,
            )
            vortex_sidecar = vortex_profile / Path(*MO2_PRIORITY_RELATIVE_PATH.parts)
            self.assertTrue(vortex_sidecar.is_file())
            self.assertEqual(vortex_stats["mo2PrioritySnapshotWritten"], 1)
            vortex_meta, vortex_files = capture_vortex_profile_payload(
                user_data, "skyrimspecialedition", "Skyrim Special Edition", "profile-123", {},
                {"profile_membership": True, "plugin_order": False, "save_games": False, "game_settings": False},
                LOGGER,
            )
            self.assertIn(MO2_PRIORITY_MEMBER, vortex_files)
            self.assertEqual(vortex_meta["mo2PrioritySnapshotId"], metadata["mo2PrioritySnapshotId"])

    def test_profile_membership_selection_excludes_priority_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            profile = self._profile(Path(temp))
            metadata, files = capture_mo2_profile_payload(
                profile, "skyrimspecialedition",
                {"profile_membership": False, "plugin_order": False, "save_games": False, "game_settings": False},
                LOGGER,
            )
            self.assertNotIn(MO2_PRIORITY_MEMBER, files)
            self.assertEqual(metadata["mo2PriorityFiles"], [])
            self.assertIsNone(metadata["mo2PrioritySnapshotId"])

    def test_backup_respects_profile_membership_selection_for_sidecar(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "instance"
            profile = root / "profiles" / "Source" / "mvtb"
            profile.mkdir(parents=True)
            sidecar = profile / "mo2-priority.json"
            sidecar.write_text("{}", encoding="utf-8")
            self.assertTrue(_backup_path_selected(sidecar, root, "mo2_instance", {"profile_membership": True}))
            self.assertFalse(_backup_path_selected(sidecar, root, "mo2_instance", {"profile_membership": False}))

    def test_mo2_to_mo2_clone_keeps_disabled_mods_and_separator_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source_root = root / "source"
            target_root = root / "target"
            for instance in (source_root, target_root):
                (instance / "mods").mkdir(parents=True)
                (instance / "profiles").mkdir()
            for name in ("Enabled Mod", "Disabled Mod"):
                (source_root / "mods" / name).mkdir()
                (target_root / "mods" / name).mkdir()
            source_profile = source_root / "profiles" / "Original"
            source_profile.mkdir()
            original = "# native\n+Enabled Mod\n+Utilities_separator\n-Disabled Mod\n*Creation Club: cc-example\n"
            (source_profile / "modlist.txt").write_text(original, encoding="utf-8")
            (source_profile / "settings.ini").write_text("[General]\n", encoding="utf-8")
            stats = clone_mo2_profile(source_root, "Original", target_root, "Cloned", LOGGER, game_id="skyrimspecialedition")
            cloned_profile = target_root / "profiles" / "Cloned"
            cloned = cloned_profile / "modlist.txt"
            self.assertEqual(cloned.read_bytes(), (source_profile / "modlist.txt").read_bytes())
            source_snapshot = source_profile / Path(*MO2_PRIORITY_RELATIVE_PATH.parts)
            cloned_snapshot = cloned_profile / Path(*MO2_PRIORITY_RELATIVE_PATH.parts)
            self.assertTrue(source_snapshot.is_file())
            self.assertTrue(cloned_snapshot.is_file())
            source_snapshot_data = read_mo2_priority_snapshot(source_snapshot.read_bytes())
            cloned_snapshot_data = read_mo2_priority_snapshot(cloned_snapshot.read_bytes())
            self.assertEqual(cloned_snapshot_data["gameId"], "skyrimspecialedition")
            self.assertEqual(source_snapshot_data["sourceProfile"], "Original")
            self.assertEqual(cloned_snapshot_data["sourceProfile"], "Cloned")
            self.assertNotEqual(source_snapshot_data["snapshotId"], cloned_snapshot_data["snapshotId"])
            self.assertEqual(stats["activeMods"], 1)
            self.assertEqual(stats["disabledMods"], 1)
            self.assertEqual(stats["separatorEntriesPreserved"], 1)
            self.assertEqual(stats["foreignEntries"], 1)
            self.assertTrue((target_root / "mods" / "Utilities_separator").is_dir())
            self.assertEqual(stats["missingTargetMods"], [])

    def test_mo2_export_bundle_contains_snapshot_and_attaches_it_to_active_records(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods = root / "mods"
            profile = root / "profiles" / "Profile One"
            (mods / "Mod A").mkdir(parents=True)
            (mods / "Mod B").mkdir()
            profile.mkdir(parents=True)
            (mods / "Mod A" / "meta.ini").write_text("[General]\nversion=1.0\n", encoding="utf-8")
            (mods / "Mod B" / "meta.ini").write_text("[General]\nversion=2.0\n", encoding="utf-8")
            (profile / "modlist.txt").write_text("+Mod B\n+Mod A\n+Utilities_separator\n*Creation Club: cc-example\n", encoding="utf-8")
            output = root / "source.mvtb"
            export_mo2(
                mods, profile, "skyrimspecialedition", "Profile One", None, None, output, LOGGER,
                selection={"profile_membership": True, "plugin_order": False, "save_games": False,
                           "game_settings": False, "dependencies": False, "fomod": False, "mod_rules": False,
                           "loot_userlist": False},
            )
            manifest, members = _manifest_and_members(output)
            self.assertIn(MO2_PRIORITY_MEMBER, members)
            snapshot = read_mo2_priority_snapshot(members[MO2_PRIORITY_MEMBER])
            self.assertIsNotNone(snapshot)
            active_records = {record.get("name"): record for record in manifest["mods"]}
            self.assertEqual(set(active_records), {"Mod A", "Mod B"})
            mo2_a = active_records["Mod A"]["extensions"]["mo2"]
            mo2_b = active_records["Mod B"]["extensions"]["mo2"]
            # File rows are bottom-to-top. The last row is the top MO2 entry
            # (priority 0), while the first row is lower and wins conflicts.
            self.assertEqual(mo2_a["prioritySnapshotId"], snapshot["snapshotId"])
            self.assertEqual(mo2_a["sourceOrderIndex"], 1)
            self.assertEqual(mo2_a["paneOrderIndex"], 2)
            self.assertEqual(mo2_a["priorityFromProfile"], 2)
            self.assertEqual(mo2_b["sourceOrderIndex"], 0)
            self.assertEqual(mo2_b["paneOrderIndex"], 3)
            self.assertEqual(mo2_b["priorityFromProfile"], 3)

    def test_mo2_to_vortex_file_conflict_rule_uses_reversed_modlist_priority(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            mods = root / "mods"
            profile = root / "profiles" / "Profile One"
            for name in ("Mod A", "Mod B"):
                folder = mods / name
                folder.mkdir(parents=True)
                (folder / "meshes").mkdir()
                (folder / "meshes" / "shared.nif").write_bytes(name.encode("utf-8"))
                (folder / "meta.ini").write_text("[General]\nversion=1.0\n", encoding="utf-8")
            profile.mkdir(parents=True)
            # modlist.txt is bottom-to-top: B is lower and must win over A.
            (profile / "modlist.txt").write_text("+Mod B\n+Mod A\n", encoding="utf-8")
            output = root / "source.mvtb"
            export_mo2(
                mods, profile, "skyrimspecialedition", "Profile One", None, None, output, LOGGER,
                selection={"profile_membership": True, "plugin_order": False, "save_games": False,
                           "game_settings": False, "dependencies": False, "fomod": False,
                           "mod_rules": False, "loot_userlist": False},
            )
            manifest, _members = _manifest_and_members(output)
            source_profile = manifest["profiles"][0]
            records_by_ref = {record["id"]: record for record in manifest["mods"]}
            refs_by_name = {record["name"]: record["id"] for record in manifest["mods"]}
            ref_a, ref_b = refs_by_name["Mod A"], refs_by_name["Mod B"]
            priorities = {entry["modRef"]: entry["priority"] for entry in source_profile["mods"]}
            self.assertLess(priorities[ref_a], priorities[ref_b])

            analysis, _conflict_pairs, target_edges = _build_mo2_overwrite_analysis(
                source_profile["mods"],
                {"meshes/shared.nif": [ref_a, ref_b]},
                {"meshes/shared.nif": "meshes/shared.nif"},
                records_by_ref,
                {ref_a: "vortex-a", ref_b: "vortex-b"},
                priorities,
                set(),
            )
            self.assertEqual(len(analysis["pairs"]), 1)
            self.assertEqual(analysis["pairs"][0]["loserSourceRef"], ref_a)
            self.assertEqual(analysis["pairs"][0]["winnerSourceRef"], ref_b)
            self.assertEqual(len(target_edges), 1)
            new_mods = {"vortex-a": {"rules": []}, "vortex-b": {"rules": []}}
            graph = {"vortex-a": set(), "vortex-b": set()}
            outcome = _apply_mo2_priority_conflict_rule("vortex-a", "vortex-b", new_mods, graph)
            self.assertEqual(outcome, "added")
            self.assertEqual(new_mods["vortex-b"]["rules"], [
                {"type": "after", "reference": {"id": "vortex-a"}},
            ])

    def test_preserved_priority_maps_are_validated_and_applied_before_new_vortex_mods(self):
        snapshot_id = "c" * 64
        # Legacy v1 snapshot: file index 0 is the bottom row, so restore by
        # reversing the file index. The metadata map stores the raw index.
        snapshot = {
            "snapshotId": snapshot_id,
            "entries": [
                {"name": "Mod B", "marker": "+", "sourceOrderIndex": 0},
                {"name": "Mod A", "marker": "+", "sourceOrderIndex": 1},
            ],
        }
        record_a = {"extensions": {"vortex": {"modAttributes": {"mvtbMo2PrioritySnapshots": {
            snapshot_id: {"sourceFolderName": "Mod A", "sourceOrderIndex": 1},
        }}}}}
        record_b = {"extensions": {"vortex": {"modAttributes": {"mvtbMo2PrioritySnapshots": {
            snapshot_id: {"sourceFolderName": "Mod B", "sourceOrderIndex": 0},
        }}}}}
        self.assertEqual(_preserved_mo2_priority_for_vortex_record(record_a, snapshot, snapshot_id), (0, "Mod A"))
        self.assertEqual(_preserved_mo2_priority_for_vortex_record(record_b, snapshot, snapshot_id), (1, "Mod B"))
        matched = [
            {"modRef": "a", "targetName": "Mod A target", "preservedMo2Priority": 0},
            {"modRef": "new", "targetName": "New Vortex mod", "preservedMo2Priority": None},
            {"modRef": "b", "targetName": "Mod B target", "preservedMo2Priority": 1},
        ]
        ordered, basis, count = _apply_preserved_mo2_priority_order(matched, snapshot, snapshot_id, LOGGER)
        self.assertEqual([item["modRef"] for item in ordered], ["a", "b", "new"])
        self.assertEqual(basis, "preserved_mo2_profile_priority_baseline")
        self.assertEqual(count, 2)
        stale_record = {"extensions": {"vortex": {"modAttributes": {"mvtbMo2PrioritySnapshots": {
            snapshot_id: {"sourceFolderName": "Different Mod", "sourceOrderIndex": 1},
        }}}}}
        self.assertEqual(_preserved_mo2_priority_for_vortex_record(stale_record, snapshot, snapshot_id), (None, None))


    def test_schema_two_snapshot_uses_normalized_pane_order_and_checks_mapping(self):
        snapshot_id = "d" * 64
        snapshot = {
            "schemaVersion": 2,
            "snapshotId": snapshot_id,
            "entries": [
                {"name": "Bottom Mod", "marker": "+", "sourceOrderIndex": 0, "paneOrderIndex": 1},
                {"name": "Top Mod", "marker": "+", "sourceOrderIndex": 1, "paneOrderIndex": 0},
            ],
        }
        bottom = {"extensions": {"vortex": {"modAttributes": {"mvtbMo2PrioritySnapshots": {
            snapshot_id: {"sourceFolderName": "Bottom Mod", "sourceOrderIndex": 0, "paneOrderIndex": 1},
        }}}}}
        top = {"extensions": {"vortex": {"modAttributes": {"mvtbMo2PrioritySnapshots": {
            snapshot_id: {"sourceFolderName": "Top Mod", "sourceOrderIndex": 1, "paneOrderIndex": 0},
        }}}}}
        self.assertEqual(_preserved_mo2_priority_for_vortex_record(bottom, snapshot, snapshot_id), (1, "Bottom Mod"))
        self.assertEqual(_preserved_mo2_priority_for_vortex_record(top, snapshot, snapshot_id), (0, "Top Mod"))
        wrong = {"extensions": {"vortex": {"modAttributes": {"mvtbMo2PrioritySnapshots": {
            snapshot_id: {"sourceFolderName": "Bottom Mod", "sourceOrderIndex": 0, "paneOrderIndex": 0},
        }}}}}
        self.assertEqual(_preserved_mo2_priority_for_vortex_record(wrong, snapshot, snapshot_id), (None, None))

    def test_manifest_selection_removes_priority_snapshot_when_profile_membership_is_unselected(self):
        profile = {"extensions": {"transferBridge": {"profileData": {
            "mo2PriorityFiles": [MO2_PRIORITY_MEMBER], "mo2PrioritySnapshotId": "d" * 64,
        }}}}
        manifest = {"source": {"manager": "mo2"}, "mods": [], "profiles": [profile], "extensions": {}}
        selected = apply_manifest_selection(manifest, {"profile_membership": False}, LOGGER)
        data = selected["profiles"][0]["extensions"]["transferBridge"]["profileData"]
        self.assertEqual(data["mo2PriorityFiles"], [])
        self.assertIsNone(data["mo2PrioritySnapshotId"])

    def test_vortex_mod_attributes_store_and_merge_per_profile_priority_without_overwriting_other_profiles(self):
        sid_a = "a" * 64
        sid_b = "b" * 64
        record = {
            "id": "mod-ref", "name": "Example Mod", "version": "1.0",
            "extensions": {"mo2": {"prioritySnapshotId": sid_a, "priorityFromProfile": 7,
                                    "sourceOrderIndex": 2, "paneOrderIndex": 7,
                                    "sourceFolderName": "Example Mod"}},
        }
        incoming = _mod_attributes(record, "skyrimspecialedition", 1000, 20,
                                   transfer_selection={"profile_membership": True})
        self.assertEqual(incoming["mvtbMo2PrioritySnapshots"][sid_a], {
            "sourceFolderName": "Example Mod", "sourceOrderIndex": 2, "paneOrderIndex": 7,
        })
        existing = {"attributes": {"name": "vortex-key", "mvtbMo2PrioritySnapshots": {
            sid_b: {"sourceFolderName": "Example Mod", "sourceOrderIndex": 2},
        }}}
        updated = _merge_selected_vortex_metadata(existing, record, "skyrimspecialedition", 1000, "vortex-key",
                                                   {"profile_membership": True})
        snapshots = updated["attributes"]["mvtbMo2PrioritySnapshots"]
        self.assertIn(sid_a, snapshots)
        self.assertIn(sid_b, snapshots)
        cleaned = _safe_vortex_mod_attributes({"mvtbMo2PrioritySnapshots": snapshots, "accessToken": "secret"})
        self.assertEqual(set(cleaned["mvtbMo2PrioritySnapshots"]), {sid_a, sid_b})
        self.assertEqual(cleaned["mvtbMo2PrioritySnapshots"][sid_a]["paneOrderIndex"], 7)
        self.assertNotIn("accessToken", cleaned)

        # Vortex -> Vortex must carry its already-stored profile history forward
        # even when the source record has no MO2 extension (the history lives in
        # Vortex mod attributes after the first MO2 -> Vortex migration).
        vortex_source_record = {
            "id": "vortex-mod-ref", "name": "Example Mod", "version": "1.0",
            "extensions": {"vortex": {"modAttributes": {
                "mvtbMo2PrioritySnapshots": {
                    sid_a: {"sourceFolderName": "Example Mod", "sourceOrderIndex": 7},
                    sid_b: {"sourceFolderName": "Example Mod", "sourceOrderIndex": 2},
                },
            }}},
        }
        vortex_to_vortex_incoming = _mod_attributes(
            vortex_source_record, "skyrimspecialedition", 2000, 20,
            transfer_selection={"profile_membership": True},
        )
        self.assertEqual(set(vortex_to_vortex_incoming["mvtbMo2PrioritySnapshots"]), {sid_a, sid_b})
        vortex_target = {"attributes": {"name": "existing-vortex-key"}}
        vortex_target_after = _merge_selected_vortex_metadata(
            vortex_target, vortex_source_record, "skyrimspecialedition", 2000,
            "existing-vortex-key", {"profile_membership": True},
        )
        self.assertEqual(set(vortex_target_after["attributes"]["mvtbMo2PrioritySnapshots"]), {sid_a, sid_b})


if __name__ == "__main__":
    unittest.main()


class SelectionDefaultsTests(unittest.TestCase):
    def test_requires_recommends_option_defaults_off_without_disabling_load_order_rules(self):
        from mo2_vortex_bridge.selection import DEFAULT_SELECTION, normalize_selection

        self.assertFalse(DEFAULT_SELECTION["requires_recommends"])
        self.assertFalse(normalize_selection(None)["requires_recommends"])
        self.assertTrue(DEFAULT_SELECTION["mod_rules"])
        self.assertTrue(normalize_selection(None)["mod_rules"])
        self.assertTrue(normalize_selection({"requires_recommends": "on"})["requires_recommends"])
        self.assertFalse(normalize_selection({"requires_recommends": "off"})["requires_recommends"])

    def test_requires_separator_option_defaults_off_and_is_in_profile_rules_group(self):
        from mo2_vortex_bridge.selection import DEFAULT_SELECTION, SELECTION_UI_GROUPS, normalize_selection

        self.assertFalse(DEFAULT_SELECTION["requires_separators"])
        self.assertFalse(normalize_selection(None)["requires_separators"])
        self.assertFalse(DEFAULT_SELECTION["clean_all_separators"])
        self.assertFalse(normalize_selection(None)["clean_all_separators"])
        self.assertTrue(normalize_selection({"clean_all_separators": True})["clean_all_separators"])
        self.assertFalse(normalize_selection({"requires_separators": True, "clean_all_separators": True})["clean_all_separators"])
        self.assertTrue(any(
            group_key == "profile_rules"
            and "requires_separators" in keys
            and keys.index("clean_all_separators") == keys.index("requires_separators") + 1
            for group_key, keys in SELECTION_UI_GROUPS
        ))
