# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import tempfile
import unittest
from pathlib import Path

from mo2_vortex_bridge.transfer_gui import _vortex_source_fingerprint
from mo2_vortex_bridge.vortex_direct import _leveldb_activity_fingerprint, _leveldb_fingerprint


class TransferPerformanceOptimizationTests(unittest.TestCase):
    def test_leveldb_fingerprint_ignores_lock_and_diagnostic_log_files(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp)
            database = source / "state.v2"
            database.mkdir()
            (database / "CURRENT").write_text("MANIFEST-000001\n", encoding="utf-8")
            (database / "MANIFEST-000001").write_text("version=1\n", encoding="utf-8")
            (database / "000002.log").write_text("wal-data\n", encoding="utf-8")

            durable_before = _leveldb_fingerprint(database)
            activity_before = _leveldb_activity_fingerprint(database)
            self.assertNotIn("000002.log", {row[0] for row in durable_before})
            self.assertIn("000002.log", {row[0] for row in activity_before})
            (database / "000002.log").write_text("wal-data-expanded\n", encoding="utf-8")
            # Numbered WAL growth must not reset the persistent-state fingerprint.
            self.assertEqual(durable_before, _leveldb_fingerprint(database))
            self.assertNotEqual(activity_before, _leveldb_activity_fingerprint(database))

            before = _vortex_source_fingerprint(source, "direct_db")
            (database / "LOCK").write_text("lock", encoding="utf-8")
            (database / "LOG").write_text("diagnostic log", encoding="utf-8")
            (database / "LOG.old").write_text("older diagnostic log", encoding="utf-8")
            unchanged = _vortex_source_fingerprint(source, "direct_db")
            self.assertEqual(before, unchanged)

            # Changes to actual persisted-state inventory still invalidate the cache.
            (database / "000003.ldb").write_bytes(b"new-table-data")
            changed = _vortex_source_fingerprint(source, "direct_db")
            self.assertNotEqual(before, changed)

    def test_json_snapshot_fingerprint_changes_when_snapshot_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp)
            snapshot_path = source / "state.json"
            snapshot_path.write_text("{}", encoding="utf-8")

            class Snapshot:
                path = snapshot_path

            before = _vortex_source_fingerprint(source, "cli_merge", Snapshot())
            snapshot_path.write_text("{\"changed\": true}", encoding="utf-8")
            changed = _vortex_source_fingerprint(source, "cli_merge", Snapshot())
            self.assertNotEqual(before, changed)


if __name__ == "__main__":
    unittest.main()

