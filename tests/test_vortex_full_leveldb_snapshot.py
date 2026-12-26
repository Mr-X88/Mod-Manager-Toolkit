# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from mo2_vortex_bridge.vortex_cli import create_bridge_vortex_cli_merge_preflight
from mo2_vortex_bridge.vortex_direct import (
    DirectVortexPreflight, create_vortex_database_snapshot,
    persist_vortex_state_backups,
)
from mo2_vortex_bridge.vortex_files import VortexStateFile
from mo2_vortex_bridge.vortex_leveldb import (
    VortexLevelDB, copy_leveldb_snapshot, load_vortex_cleanup_state,
    load_vortex_leveldb_discovery_state, clear_vortex_discovery_scan_cache,
)


class VortexNativeDualBackupTests(unittest.TestCase):
    def test_fresh_state_is_saved_to_bridge_and_vortex_native_backup_locations(self):
        logger = logging.getLogger("test.vortex-native-dual-backup")
        state = {
            "persistent": {"mods": {"skyrimse": {}}, "profiles": {"profile-a": {"gameId": "skyrimse"}}},
            "settings": {"interface": {"profilesVisible": True}},
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            target_user_data = root / "VortexUserData"
            snapshot_dir = root / "fresh-snapshot"
            snapshot_dir.mkdir()
            snapshot_path = snapshot_dir / "fresh.json"
            snapshot_path.write_text(json.dumps(state), encoding="utf-8")
            stat = snapshot_path.stat()
            snapshot = VortexStateFile(
                path=snapshot_path, root=target_user_data, kind="bridge-generated-leveldb-json",
                modified_at=__import__("datetime").datetime.fromtimestamp(stat.st_mtime, tz=__import__("datetime").timezone.utc),
                age_seconds=0.0,
            )
            preflight = DirectVortexPreflight(
                target_root=target_user_data, snapshot=snapshot, state=state, backup_mtime_ns=stat.st_mtime_ns,
            )
            bridge_backups = root / "Bridge" / "backups"

            paths = persist_vortex_state_backups(
                preflight, logger, bridge_backup_directory=bridge_backups,
            )

            bridge_file = Path(paths["bridge"])
            vortex_timestamped = Path(paths["vortex_timestamped"])
            manual = Path(paths["vortex_manual"])
            self.assertTrue(bridge_file.is_file())
            self.assertTrue(vortex_timestamped.is_file())
            self.assertEqual(manual, target_user_data / "temp" / "state_backups_full" / "manual.json")
            self.assertEqual(json.loads(bridge_file.read_text(encoding="utf-8")), state)
            self.assertEqual(json.loads(vortex_timestamped.read_text(encoding="utf-8")), state)
            self.assertEqual(json.loads(manual.read_text(encoding="utf-8")), state)

            # A pre-existing Vortex manual backup is never overwritten without
            # first preserving it in the same Vortex backup folder.
            older = dict(state)
            older["testMarker"] = "previous-manual"
            manual.write_text(json.dumps(older), encoding="utf-8")
            second = persist_vortex_state_backups(
                preflight, logger, bridge_backup_directory=bridge_backups,
            )
            self.assertEqual(json.loads(Path(second["vortex_manual"]).read_text(encoding="utf-8")), state)
            preserved = list(manual.parent.glob("manual_previous_*.json"))
            self.assertEqual(len(preserved), 1)
            self.assertEqual(json.loads(preserved[0].read_text(encoding="utf-8")), older)

            # Even a previously malformed manual.json is preserved byte-for-byte
            # before the fresh full-state backup replaces Vortex's manual slot.
            manual.write_text("previous-corrupt-manual", encoding="utf-8")
            third = persist_vortex_state_backups(
                preflight, logger, bridge_backup_directory=bridge_backups,
            )
            self.assertEqual(json.loads(Path(third["vortex_manual"]).read_text(encoding="utf-8")), state)
            invalid_previous = list(manual.parent.glob("manual_previous_*.json"))
            self.assertEqual(len(invalid_previous), 2)
            self.assertIn("previous-corrupt-manual", [item.read_text(encoding="utf-8") for item in invalid_previous])


class _FakeIterator:
    def __init__(self, rows):
        self.rows = rows
        self.closed = False

    def __iter__(self):
        return iter(self.rows)

    def close(self):
        self.closed = True


class _FakeDB:
    def __init__(self, _path, *, omit_core_from_full=False, **_kwargs):
        self.rows = [
            (b"persistent###mods###skyrimse###mod-a", b'{"name":"Mod A"}'),
            (b"persistent###profiles###profile-a", b'{"name":"Profile A","gameId":"skyrimse"}'),
            (b"persistent###downloads###files###download-a", b'{"fileName":"archive.7z"}'),
            (b"settings###gameMode###current", b'"skyrimse"'),
            (b"settings###interface###profilesVisible", b"true"),
            (b"session###gameInfo###skyrimse", b'{"domainName":"skyrimspecialedition","name":"Skyrim Special Edition"}'),
            (b"app###appVersion", b'"1.12.0"'),
            (b"app###unrelated###value", b'"keep-me"'),
        ]
        self.omit_core_from_full = omit_core_from_full
        self.iterators = []
        self.closed = False

    def iterator(self, prefix=None):
        rows = self.rows
        if prefix is not None:
            rows = [item for item in rows if item[0].startswith(prefix)]
        elif self.omit_core_from_full:
            rows = [item for item in rows if item[0].startswith(b"app###")]
        iterator = _FakeIterator(rows)
        self.iterators.append(iterator)
        # Preserve the original test's direct access to the primary iterator.
        if prefix is None:
            self.iterator_object = iterator
        return iterator

    def close(self):
        self.closed = True


def _make_leveldb_files(db_path: Path):
    db_path.mkdir(parents=True, exist_ok=True)
    (db_path / "000004.ldb").write_bytes(b"table")
    (db_path / "000003.log").write_bytes(b"log")
    (db_path / "MANIFEST-000002").write_bytes(b"manifest")
    (db_path / "CURRENT").write_text("MANIFEST-000002\n", encoding="ascii")
    (db_path / "LOCK").write_text("locked", encoding="ascii")


class VortexFullLevelDBSnapshotTests(unittest.TestCase):
    def test_snapshot_copy_is_ordered_and_excludes_lock(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source-state.v2"
            destination = root / "snapshot" / "state.v2"
            _make_leveldb_files(source)
            info = copy_leveldb_snapshot(source, destination)
            self.assertEqual(info["file_names"][0], "000004.ldb")
            self.assertEqual(info["file_names"][-1], "CURRENT")
            self.assertNotIn("LOCK", info["file_names"])
            self.assertTrue((destination / "MANIFEST-000002").is_file())
            self.assertFalse((destination / "LOCK").exists())

    def test_prefix_reader_accepts_memoryview_keys_and_values(self):
        class MemoryViewDB(_FakeDB):
            def iterator(self, prefix=None):
                rows = self.rows
                if prefix is not None:
                    rows = [item for item in rows if item[0].startswith(prefix)]
                return _FakeIterator([
                    (memoryview(key), memoryview(value)) for key, value in rows
                ])

        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "state.v2"
            db_path.mkdir()
            fake = MemoryViewDB(str(db_path))
            with VortexLevelDB(db_path, db_factory=lambda *_a, **_k: fake) as db:
                state = db.read_prefix("persistent###")
            self.assertIn("mod-a", state["persistent"]["mods"]["skyrimse"])
            self.assertIn("profile-a", state["persistent"]["profiles"])


    def test_cleanup_state_reads_only_required_vortex_hives(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            user_data = root / "user-data"
            _make_leveldb_files(user_data / "state.v2")
            fake = _FakeDB(str(user_data / "state.v2"))
            prefixes = []
            original_iterator = fake.iterator

            def tracking_iterator(prefix=None):
                prefixes.append(prefix)
                return original_iterator(prefix=prefix)

            fake.iterator = tracking_iterator
            state = load_vortex_cleanup_state(
                user_data, logging.getLogger("test.cleanup-state"),
                db_factory=lambda *_a, **_k: fake,
            )
            self.assertIn("mod-a", state["persistent"]["mods"]["skyrimse"])
            self.assertIn("profile-a", state["persistent"]["profiles"])
            self.assertNotIn("app", state)
            self.assertEqual(prefixes, [
                b"persistent###mods###",
                b"persistent###profiles###",
                b"persistent###downloads###files###",
                b"persistent###deployment###",
                b"persistent###history###",
                b"settings###mods###",
                b"settings###downloads###",
                b"settings###profiles###",
                b"settings###gameMode###",
            ])

    def test_discovery_state_reads_only_mods_profiles_and_settings_prefixes(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "state.v2"
            db_path.mkdir()
            fake = _FakeDB(str(db_path))
            prefixes = []
            original_iterator = fake.iterator

            def tracking_iterator(prefix=None):
                prefixes.append(prefix)
                return original_iterator(prefix=prefix)

            fake.iterator = tracking_iterator
            with VortexLevelDB(db_path, db_factory=lambda *_a, **_k: fake) as db:
                state = db.read_discovery_state()

            self.assertIn("mod-a", state["persistent"]["mods"]["skyrimse"])
            self.assertIn("profile-a", state["persistent"]["profiles"])
            self.assertIn("settings", state)
            self.assertNotIn("downloads", state["persistent"])
            self.assertNotIn("session", state)
            self.assertNotIn("app", state)
            self.assertEqual(prefixes, [
                b"persistent###mods###",
                b"persistent###profiles###",
                b"settings###",
            ])

    def test_discovery_state_cache_reuses_unchanged_db_and_invalidates_changed_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            user_data = root / "user-data"
            db_path = user_data / "state.v2"
            _make_leveldb_files(db_path)
            opened = []

            class StubDatabase:
                def __init__(self, _db_path, **_kwargs):
                    opened.append(1)
                    self.last_read_stats = {
                        "row_count": 2,
                        "rows_by_prefix": {"persistent###mods###": 1, "persistent###profiles###": 1},
                    }

                def __enter__(self):
                    return self

                def __exit__(self, *_args):
                    return False

                def read_discovery_state(self):
                    return {
                        "persistent": {
                            "mods": {"skyrimse": {"mod-a": {"name": "Mod A"}}},
                            "profiles": {"profile-a": {"name": "Profile A", "gameId": "skyrimse"}},
                        },
                        "settings": {},
                    }

            logger = logging.getLogger("test.vortex-discovery-cache")
            clear_vortex_discovery_scan_cache()
            try:
                with patch("mo2_vortex_bridge.vortex_leveldb.VortexLevelDB", StubDatabase), \
                     patch("mo2_vortex_bridge.vortex_files.resolve_vortex_user_data_folder", return_value=user_data):
                    first = load_vortex_leveldb_discovery_state(user_data, logger)
                    first["persistent"]["mods"]["skyrimse"]["mod-a"]["name"] = "mutated caller copy"
                    second = load_vortex_leveldb_discovery_state(user_data, logger)
                    self.assertEqual(len(opened), 1)
                    self.assertEqual(second["persistent"]["mods"]["skyrimse"]["mod-a"]["name"], "Mod A")

                    (db_path / "000004.ldb").write_bytes(b"changed-table-size")
                    third = load_vortex_leveldb_discovery_state(user_data, logger)
                    self.assertEqual(len(opened), 2)
                    self.assertEqual(third["persistent"]["profiles"]["profile-a"]["gameId"], "skyrimse")
            finally:
                clear_vortex_discovery_scan_cache()

    def test_read_only_snapshot_refuses_write_patch(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "state.v2"
            db_path.mkdir()
            fake = _FakeDB(str(db_path))
            with VortexLevelDB(db_path, db_factory=lambda *_a, **_k: fake, read_only=True) as db:
                with self.assertRaisesRegex(RuntimeError, "read-only"):
                    db.write_patch({"persistent": {"profiles": {"x": {"name": "x"}}}})

    def test_read_full_state_keeps_all_hives_and_closes_iterator(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "state.v2"
            db_path.mkdir()
            fake = _FakeDB(str(db_path))
            with VortexLevelDB(db_path, db_factory=lambda *_a, **_k: fake) as db:
                state = db.read_full_state()
            self.assertEqual(state["persistent"]["mods"]["skyrimse"]["mod-a"]["name"], "Mod A")
            self.assertEqual(state["app"]["unrelated"]["value"], "keep-me")
            self.assertTrue(fake.iterator_object.closed)
            self.assertTrue(fake.closed)

    def test_direct_read_state_includes_session_game_identity_and_app_version(self):
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "state.v2"
            db_path.mkdir()
            fake = _FakeDB(str(db_path))
            prefixes = []
            original_iterator = fake.iterator

            def tracking_iterator(prefix=None):
                prefixes.append(prefix)
                return original_iterator(prefix=prefix)

            fake.iterator = tracking_iterator
            with VortexLevelDB(db_path, db_factory=lambda *_a, **_k: fake) as db:
                state = db.read_state()

            self.assertEqual(
                state["session"]["gameInfo"]["skyrimse"]["domainName"],
                "skyrimspecialedition",
            )
            self.assertEqual(state["app"]["appVersion"], "1.12.0")
            self.assertEqual(prefixes, [
                b"persistent###", b"settings###", b"session###", b"app###",
            ])

    def test_direct_state_reader_matches_full_snapshot_for_transfer_hives(self):
        """The targeted reader must be a value-identical subset of the full DB scan."""
        with tempfile.TemporaryDirectory() as temp:
            db_path = Path(temp) / "state.v2"
            db_path.mkdir()
            full_db = _FakeDB(str(db_path))
            direct_db = _FakeDB(str(db_path))
            with VortexLevelDB(db_path, db_factory=lambda *_a, **_k: full_db) as db:
                full_state = db.read_full_state()
            with VortexLevelDB(db_path, db_factory=lambda *_a, **_k: direct_db) as db:
                direct_state = db.read_state()

            for hive in ("persistent", "settings", "session", "app"):
                self.assertEqual(direct_state.get(hive), full_state.get(hive), hive)

    def test_bridge_creates_verified_full_json_merge_base(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            user_data = root / "vortex-user-data"
            _make_leveldb_files(user_data / "state.v2")
            snapshot_dir = root / "backups"
            fake_db = _FakeDB(str(user_data / "state.v2"))
            opened = {}
            def db_factory(path, **kwargs):
                opened["path"] = Path(path)
                opened["kwargs"] = kwargs
                return fake_db
            with patch.dict(os.environ, {"MVTB_PLYVEL_NEXT_AVAILABLE": "1"}):
                preflight = create_bridge_vortex_cli_merge_preflight(
                    user_data, snapshot_dir, logging.getLogger("test.full-snapshot"),
                    db_factory=db_factory,
                )
            self.assertIsNotNone(preflight)
            self.assertTrue(opened["kwargs"].get("read_only"))
            self.assertNotEqual(opened["path"], user_data / "state.v2")
            self.assertEqual(preflight.snapshot.kind, "bridge-generated-leveldb-json")
            self.assertTrue(preflight.snapshot.path.is_file())
            document = json.loads(preflight.snapshot.path.read_text(encoding="utf-8"))
            self.assertEqual(document["app"]["unrelated"]["value"], "keep-me")
            self.assertIn("profile-a", document["persistent"]["profiles"])
            self.assertEqual(preflight.state["settings"]["gameMode"]["current"], "skyrimse")
            self.assertEqual(preflight.backup_mtime_ns, preflight.snapshot.path.stat().st_mtime_ns)


    def test_bridge_repairs_incomplete_full_iterator_with_core_prefix_reads(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            user_data = root / "vortex-user-data"
            _make_leveldb_files(user_data / "state.v2")
            snapshot_dir = root / "backups"
            fake_db = _FakeDB(str(user_data / "state.v2"), omit_core_from_full=True)
            with patch.dict(os.environ, {"MVTB_PLYVEL_NEXT_AVAILABLE": "1"}):
                preflight = create_bridge_vortex_cli_merge_preflight(
                    user_data, snapshot_dir, logging.getLogger("test.full-snapshot-prefix-repair"),
                    db_factory=lambda *_a, **_k: fake_db,
                )
            self.assertIsNotNone(preflight)
            document = json.loads(preflight.snapshot.path.read_text(encoding="utf-8"))
            self.assertEqual(document["persistent"]["mods"]["skyrimse"]["mod-a"]["name"], "Mod A")
            self.assertIn("profile-a", document["persistent"]["profiles"])
            self.assertEqual(document["settings"]["gameMode"]["current"], "skyrimse")
            # Data from the full scan outside the two repaired hives is retained.
            self.assertEqual(document["app"]["unrelated"]["value"], "keep-me")
            self.assertEqual(len(fake_db.iterators), 3)
            self.assertTrue(all(iterator.closed for iterator in fake_db.iterators))

    def test_bridge_accepts_empty_vortex_mod_catalog_and_synthesizes_mods_branch(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            user_data = root / "vortex-user-data"
            _make_leveldb_files(user_data / "state.v2")
            snapshot_dir = root / "backups"

            class EmptyModsDB(_FakeDB):
                def __init__(self, path, **kwargs):
                    super().__init__(path, **kwargs)
                    self.rows = [
                        (key, value) for key, value in self.rows
                        if not key.startswith(b"persistent###mods###")
                    ]

            fake_db = EmptyModsDB(str(user_data / "state.v2"))
            with patch.dict(os.environ, {"MVTB_PLYVEL_NEXT_AVAILABLE": "1"}):
                preflight = create_bridge_vortex_cli_merge_preflight(
                    user_data, snapshot_dir, logging.getLogger("test.full-snapshot-empty-mod-catalog"),
                    db_factory=lambda *_a, **_k: fake_db,
                )

            self.assertIsNotNone(preflight)
            document = json.loads(preflight.snapshot.path.read_text(encoding="utf-8"))
            self.assertEqual(document["persistent"]["mods"], {})
            self.assertIn("profile-a", document["persistent"]["profiles"])
            self.assertEqual(document["settings"]["gameMode"]["current"], "skyrimse")
            self.assertEqual(document["app"]["unrelated"]["value"], "keep-me")
            self.assertTrue(preflight.state["persistent"]["mods"] == {})

    def test_an_instance_without_any_profile_is_accepted(self):
        """Vortex stores no profiles after its last managed game was removed."""
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            user_data = root / "vortex-user-data"
            _make_leveldb_files(user_data / "state.v2")

            def without(*prefixes):
                database = _FakeDB(str(user_data / "state.v2"))
                database.rows = [row for row in database.rows if not row[0].startswith(prefixes)]
                return lambda *_a, **_k: database

            logger = logging.getLogger("test.full-snapshot-no-profiles")
            with patch.dict(os.environ, {"MVTB_PLYVEL_NEXT_AVAILABLE": "1"}):
                preflight = create_vortex_database_snapshot(
                    user_data, root / "backups", logger,
                    db_factory=without(b"persistent###mods###", b"persistent###profiles###"))
                self.assertEqual(preflight.state["persistent"]["profiles"], {})
                self.assertEqual(preflight.state["persistent"]["mods"], {})
                for damaged in (b"persistent###", b"settings###"):
                    self.assertIsNone(create_vortex_database_snapshot(
                        user_data, root / "backups", logger, db_factory=without(damaged)))

    def test_without_database_binding_the_state_comes_from_vortex_or_not_at_all(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            user_data = root / "vortex-user-data"
            (user_data / "state.v2").mkdir(parents=True)
            with patch.dict(os.environ, {"MVTB_PLYVEL_NEXT_AVAILABLE": "0"}):
                logger = logging.getLogger("test.full-snapshot-no-binding")
                self.assertIsNone(create_vortex_database_snapshot(user_data, root / "backups", logger))
                executable = root / "Vortex.exe"
                executable.write_bytes(b"not executed")
                answers = [
                    SimpleNamespace(returncode=0, stderr="", stdout="\n".join([
                        "BROKEN LOGGING: info start-up message",
                        'persistent.mods.skyrimse.SkyUI v5.2-12604.id = "SkyUI v5.2-12604"',
                        'settings.gameMode.current = "skyrimse"',
                    ])),
                    SimpleNamespace(returncode=1, stderr="", stdout=""),
                ]
                preflights = [
                    create_bridge_vortex_cli_merge_preflight(
                        user_data, root / "backups", logger, vortex_executable=executable,
                        runner=lambda *_a, _answer=answer, **_k: _answer,
                    ) for answer in answers
                ]
            self.assertEqual(preflights[0].snapshot.kind, "bridge-generated-vortex-cli-json")
            self.assertEqual(
                preflights[0].state["persistent"]["mods"],
                {"skyrimse": {"SkyUI v5.2-12604": {"id": "SkyUI v5.2-12604"}}})
            self.assertIsNone(preflights[1])
