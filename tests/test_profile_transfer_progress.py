# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
from pathlib import Path
import tempfile
import unittest

from mo2_vortex_bridge.transfer import clone_mo2_profile
from mo2_vortex_bridge.transfer_gui import (
    _format_profile_transfer_progress_counter,
    _profile_transfer_phase_order,
    _profile_transfer_phase_position,
    _profile_transfer_progress_percent,
    _vortex_source_scan_matches_current_source,
    _vortex_source_state_read_mode,
)


class ProfileTransferProgressTests(unittest.TestCase):
    def test_progress_bar_splits_three_phase_mo2_target_into_equal_segments(self):
        self.assertEqual(_profile_transfer_progress_percent(0, 10, "scan"), 0)
        self.assertEqual(_profile_transfer_progress_percent(5, 10, "scan"), 16)
        self.assertEqual(_profile_transfer_progress_percent(10, 10, "scan", completed=True), 32)
        self.assertEqual(_profile_transfer_progress_percent(0, 10, "transfer"), 33)
        self.assertEqual(_profile_transfer_progress_percent(5, 10, "transfer"), 49)
        self.assertEqual(_profile_transfer_progress_percent(10, 10, "transfer", completed=True), 65)
        self.assertEqual(_profile_transfer_progress_percent(0, 10, "profile_data"), 66)
        self.assertEqual(_profile_transfer_progress_percent(10, 10, "profile_data", completed=True), 99)
        self.assertEqual(_profile_transfer_progress_percent(0, 0, "complete"), 100)

    def test_five_phase_vortex_target_bar_uses_exact_20_percent_segments(self):
        config = {"backup_enabled": True, "manifest_enabled": True}
        self.assertEqual(_profile_transfer_progress_percent(0, 1, "backup", **config), 0)
        self.assertEqual(_profile_transfer_progress_percent(1, 1, "backup", completed=True, **config), 19)
        self.assertEqual(_profile_transfer_progress_percent(0, 230, "scan", **config), 20)
        self.assertEqual(_profile_transfer_progress_percent(230, 230, "scan", completed=True, **config), 39)
        self.assertEqual(_profile_transfer_progress_percent(0, 230, "transfer", **config), 40)
        self.assertEqual(_profile_transfer_progress_percent(230, 230, "transfer", completed=True, **config), 59)
        self.assertEqual(_profile_transfer_progress_percent(0, 3, "profile_data", **config), 60)
        self.assertEqual(_profile_transfer_progress_percent(3, 3, "profile_data", completed=True, **config), 79)
        self.assertEqual(_profile_transfer_progress_percent(0, 230, "manifest", **config), 80)
        self.assertEqual(_profile_transfer_progress_percent(230, 230, "manifest", completed=True, **config), 99)
        self.assertEqual(_profile_transfer_progress_percent(0, 0, "complete", **config), 100)

    def test_four_phase_vortex_target_without_backup_uses_quarters(self):
        config = {"backup_enabled": False, "manifest_enabled": True}
        self.assertEqual(_profile_transfer_progress_percent(0, 1, "scan", **config), 0)
        self.assertEqual(_profile_transfer_progress_percent(1, 1, "scan", completed=True, **config), 24)
        self.assertEqual(_profile_transfer_progress_percent(0, 1, "transfer", **config), 25)
        self.assertEqual(_profile_transfer_progress_percent(1, 1, "transfer", completed=True, **config), 49)
        self.assertEqual(_profile_transfer_progress_percent(0, 1, "profile_data", **config), 50)
        self.assertEqual(_profile_transfer_progress_percent(1, 1, "profile_data", completed=True, **config), 74)
        self.assertEqual(_profile_transfer_progress_percent(0, 1, "manifest", **config), 75)
        self.assertEqual(_profile_transfer_progress_percent(1, 1, "manifest", completed=True, **config), 99)

    def test_scan_counter_shows_phase_and_actual_scanned_mod_count(self):
        templates = {"transfer_progress_scan_mods": "{phase}/{phase_total} Scan mods: {current}/{total}"}
        label = _format_profile_transfer_progress_counter(
            {"phase": "scan", "kind": "scan", "current": 20, "total": 230}, templates.get,
        )
        self.assertEqual(label, "1/3 Scan mods: 20/230")
        self.assertEqual(_profile_transfer_progress_percent(20, 230, "scan"), 2)

    def test_transfer_counter_shows_target_mod_count_not_percentage_count(self):
        templates = {"transfer_progress_transfer_mods": "{phase}/{phase_total} Transfer mods: {current}/{total}"}
        label = _format_profile_transfer_progress_counter(
            {"phase": "transfer", "kind": "mods", "current": 20, "total": 230}, templates.get,
        )
        self.assertEqual(label, "2/3 Transfer mods: 20/230")
        self.assertEqual(_profile_transfer_progress_percent(20, 230, "transfer"), 35)

    def test_scan_subphases_use_their_own_counter_caption(self):
        templates = {
            "transfer_progress_scan_conflicts": "{phase}/{phase_total} Scan file conflicts: {current}/{total}",
            "transfer_progress_scan_fomod": "{phase}/{phase_total} Check FOMOD archives: {current}/{total}",
        }
        conflicts = _format_profile_transfer_progress_counter(
            {"phase": "scan", "kind": "file-conflicts", "current": 3, "total": 45}, templates.get,
        )
        fomod = _format_profile_transfer_progress_counter(
            {"phase": "scan", "kind": "fomod_archive_check", "current": 7, "total": 12}, templates.get,
        )
        self.assertEqual(conflicts, "1/3 Scan file conflicts: 3/45")
        self.assertEqual(fomod, "1/3 Check FOMOD archives: 7/12")

    def test_transfer_profile_data_and_completion_have_distinct_statuses(self):
        templates = {
            "transfer_progress_transfer_data": "{phase}/{phase_total} Transfer profile data: {current}/{total}",
            "transfer_progress_complete": "{phase}/{phase_total} Transfer complete",
        }
        data_label = _format_profile_transfer_progress_counter(
            {"phase": "profile_data", "kind": "data", "current": 1, "total": 3}, templates.get,
        )
        complete_label = _format_profile_transfer_progress_counter(
            {"phase": "complete", "kind": "mods", "current": 0, "total": 0}, templates.get,
        )
        self.assertEqual(data_label, "3/3 Transfer profile data: 1/3")
        self.assertEqual(complete_label, "3/3 Transfer complete")

    def test_phase_numbering_is_modular_for_backup_and_vortex_manifest(self):
        self.assertEqual(_profile_transfer_phase_order(False, False), ("scan", "transfer", "profile_data"))
        self.assertEqual(_profile_transfer_phase_order(True, False), ("backup", "scan", "transfer", "profile_data"))
        self.assertEqual(
            _profile_transfer_phase_order(True, True),
            ("backup", "scan", "transfer", "profile_data", "manifest"),
        )
        self.assertEqual(_profile_transfer_phase_order(False, True), ("scan", "transfer", "profile_data", "manifest"))
        self.assertEqual(_profile_transfer_phase_position("backup", True, True), (1, 5))
        self.assertEqual(_profile_transfer_phase_position("scan", True, True), (2, 5))
        self.assertEqual(_profile_transfer_phase_position("transfer", True, True), (3, 5))
        self.assertEqual(_profile_transfer_phase_position("profile_data", True, True), (4, 5))
        self.assertEqual(_profile_transfer_phase_position("manifest", True, True), (5, 5))
        self.assertEqual(_profile_transfer_phase_position("complete", True, True), (5, 5))
        self.assertEqual(_profile_transfer_phase_position("complete", False, True), (4, 4))

    def test_quick_backup_caption_uses_destination_manager_name_without_brackets(self):
        templates = {"transfer_progress_create_backup": "{phase}/{phase_total} Create {manager} Backup"}
        mo2_backup = _format_profile_transfer_progress_counter(
            {"phase": "backup", "kind": "backup", "manager": "MO2", "backup_enabled": True,
                "manifest_enabled": True}, templates.get,
        )
        vortex_backup = _format_profile_transfer_progress_counter(
            {"phase": "backup", "kind": "backup", "manager": "Vortex", "backup_enabled": True,
                "manifest_enabled": True}, templates.get,
        )
        self.assertEqual(mo2_backup, "1/5 Create MO2 Backup")
        self.assertEqual(vortex_backup, "1/5 Create Vortex Backup")
        self.assertNotIn("(", mo2_backup)
        self.assertNotIn(")", mo2_backup)

    def test_five_phase_captions_match_requested_vortex_target_sequence(self):
        templates = {
            "transfer_progress_create_backup": "{phase}/{phase_total} Create {manager} Backup",
            "transfer_progress_scan_mods": "{phase}/{phase_total} Mods scan: {current}/{total}",
            "transfer_progress_transfer_mods": "{phase}/{phase_total} Mods transfer: {current}/{total}",
            "transfer_progress_transfer_data": "{phase}/{phase_total} Profile data: {current}/{total}",
            "transfer_progress_manifest_check": "{phase}/{phase_total} Quick manifest structure check: {current}/{total}",
            "transfer_progress_complete": "{phase}/{phase_total} Transfer complete",
        }
        translate = templates.get
        common = {"backup_enabled": True, "manifest_enabled": True}
        self.assertEqual(_format_profile_transfer_progress_counter(
            {"phase": "backup", "kind": "backup", "manager": "Vortex", **common}, translate,
        ), "1/5 Create Vortex Backup")
        self.assertEqual(_format_profile_transfer_progress_counter(
            {"phase": "scan", "kind": "mods", "current": 20, "total": 230, **common}, translate,
        ), "2/5 Mods scan: 20/230")
        self.assertEqual(_format_profile_transfer_progress_counter(
            {"phase": "transfer", "kind": "mods", "current": 20, "total": 230, **common}, translate,
        ), "3/5 Mods transfer: 20/230")
        self.assertEqual(_format_profile_transfer_progress_counter(
            {"phase": "profile_data", "kind": "data", "current": 1, "total": 3, **common}, translate,
        ), "4/5 Profile data: 1/3")
        self.assertEqual(_format_profile_transfer_progress_counter(
            {"phase": "manifest", "kind": "manifest", "current": 20, "total": 230, **common}, translate,
        ), "5/5 Quick manifest structure check: 20/230")
        self.assertEqual(_format_profile_transfer_progress_counter(
            {"phase": "complete", "kind": "mods", **common}, translate,
        ), "5/5 Transfer complete")

    def test_manifest_status_is_hidden_when_manifest_phase_is_not_in_plan(self):
        label = _format_profile_transfer_progress_counter(
            {"phase": "manifest", "kind": "manifest", "current": 0, "total": 0,
                "backup_enabled": True, "manifest_enabled": False},
            lambda key: "{phase}/{phase_total} Manifest: {current}/{total}",
        )
        self.assertEqual(label, "")

    def test_backup_caption_is_not_shown_when_quick_backup_is_disabled(self):
        label = _format_profile_transfer_progress_counter(
            {"phase": "backup", "kind": "backup", "manager": "MO2", "backup_enabled": False},
            lambda key: "{phase}/{phase_total} Create {manager} Backup",
        )
        self.assertEqual(label, "")

    def test_progress_counter_sanitizes_invalid_and_overflowing_values(self):
        templates = {"transfer_progress_scan_mods": "{phase}/{phase_total} Scan mods: {current}/{total}"}
        label = _format_profile_transfer_progress_counter(
            {"phase": "scan", "kind": "scan", "current": 250, "total": 230}, templates.get,
        )
        self.assertEqual(label, "1/3 Scan mods: 230/230")
        invalid = _format_profile_transfer_progress_counter(
            {"phase": "scan", "kind": "scan", "current": "bad", "total": -3}, templates.get,
        )
        self.assertEqual(invalid, "1/3 Scan mods: 0/0")


    def test_rollback_counter_is_visible_and_uses_the_dedicated_translation(self):
        label = _format_profile_transfer_progress_counter(
            {"phase": "rollback", "kind": "rollback", "current": 12, "total": 40},
            {"transfer_progress_rollback": "Rollback: {current}/{total}"}.get,
        )
        self.assertEqual(label, "Rollback: 12/40")

    def test_vortex_source_read_mode_comes_from_source_state_v2_layout(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.assertEqual(_vortex_source_state_read_mode(root), "json_snapshot")
            (root / "state.v2").mkdir()
            self.assertEqual(_vortex_source_state_read_mode(root), "direct_db")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "state.v2").write_bytes(b"vortex-state-db")
            self.assertEqual(_vortex_source_state_read_mode(root), "cli_merge")

    def test_vortex_source_scan_validation_uses_source_layout_not_target_write_method(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp)
            (source / "state.v2").mkdir()
            snapshot = SimpleNamespace(root=source)
            scan = {"manager": "vortex", "read_method": "direct_db"}

            # The target may be set to cli_merge; it is deliberately not an
            # input to source-scan validity. The actual source is still LevelDB.
            self.assertTrue(_vortex_source_scan_matches_current_source(scan, snapshot, source))

    def test_vortex_source_scan_validation_rejects_changed_source_state_layout(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp)
            state_file = source / "state.v2"
            state_file.write_bytes(b"vortex-state-db")
            snapshot = SimpleNamespace(root=source)

            self.assertFalse(_vortex_source_scan_matches_current_source(
                {"manager": "vortex", "read_method": "direct_db"}, snapshot, source,
            ))
            self.assertTrue(_vortex_source_scan_matches_current_source(
                {"manager": "vortex", "read_method": "cli_merge"}, snapshot, source,
            ))

    def test_vortex_source_scan_validation_rejects_different_source_path(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first = root / "first"
            second = root / "second"
            first.mkdir()
            second.mkdir()
            (first / "state.v2").mkdir()
            (second / "state.v2").mkdir()
            self.assertFalse(_vortex_source_scan_matches_current_source(
                {"manager": "vortex", "read_method": "direct_db"},
                SimpleNamespace(root=first), second,
            ))

    def test_vortex_source_scan_validation_rejects_missing_or_non_vortex_scan(self):
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp)
            (source / "state.v2").mkdir()
            snapshot = SimpleNamespace(root=source)
            self.assertFalse(_vortex_source_scan_matches_current_source(None, snapshot, source))
            self.assertFalse(_vortex_source_scan_matches_current_source(
                {"manager": "mo2", "read_method": "direct_db"}, snapshot, source,
            ))

    def test_fast_mo2_clone_reports_scan_then_transfer_progress(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            target = root / "target"
            for instance in (source, target):
                (instance / "mods").mkdir(parents=True)
                (instance / "profiles").mkdir()
            (source / "mods" / "Example Mod").mkdir()
            (target / "mods" / "Example Mod").mkdir()
            profile = source / "profiles" / "Original"
            profile.mkdir()
            (profile / "modlist.txt").write_text("+Example Mod\n", encoding="utf-8")
            (profile / "settings.ini").write_text("[General]\n", encoding="utf-8")
            (profile / "plugins.txt").write_text("Example.esm\n", encoding="utf-8")

            scan_updates = []
            transfer_updates = []
            clone_mo2_profile(
                source, "Original", target, "Cloned", logging.getLogger("test.profile-progress"),
                scan_progress_callback=lambda current, total, label, unit: scan_updates.append(
                    (current, total, label, unit)
                ),
                transfer_progress_callback=lambda current, total, label, unit: transfer_updates.append(
                    (current, total, label, unit)
                ),
            )

            self.assertTrue(scan_updates)
            self.assertEqual(scan_updates[0][0], 0)
            self.assertEqual(scan_updates[-1][0], scan_updates[-1][1])
            self.assertTrue(transfer_updates)
            self.assertEqual(transfer_updates[0][0], 0)
            self.assertEqual(transfer_updates[-1][0], transfer_updates[-1][1])
            self.assertEqual(_profile_transfer_progress_percent(*scan_updates[-1][:2], "scan"), 32)
            self.assertEqual(_profile_transfer_progress_percent(*transfer_updates[-1][:2], "transfer"), 65)


if __name__ == "__main__":
    unittest.main()
