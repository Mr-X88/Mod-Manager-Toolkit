# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mo2_vortex_bridge import vortex_cli, vortex_direct
from mo2_vortex_bridge.vortex_files import resolve_vortex_user_data_folder


def cli_output(state):
    """Print a state the way ``Vortex.exe --get`` does."""
    from mo2_vortex_bridge.vortex_leveldb import flatten_nested_dict
    rows = flatten_nested_dict(state)
    return "\n".join(f"{key.replace('###', '.')} = {value}" for key, value in rows.items())


class VortexFileBackedStateTests(unittest.TestCase):
    def test_resolve_accepts_state_v2_file_and_returns_its_user_data_parent(self):
        with tempfile.TemporaryDirectory() as temporary:
            user_data = Path(temporary) / "profile"
            user_data.mkdir()
            state_file = user_data / "state.v2"
            state_file.write_bytes(b"duckdb-placeholder")

            self.assertEqual(resolve_vortex_user_data_folder(state_file), user_data.resolve())
            self.assertEqual(resolve_vortex_user_data_folder(user_data), user_data.resolve())

    def test_resolve_finds_unique_child_with_file_backed_state_v2(self):
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary) / "VortexSE2"
            user_data = parent / "profile"
            user_data.mkdir(parents=True)
            (user_data / "state.v2").write_bytes(b"duckdb-placeholder")

            self.assertEqual(resolve_vortex_user_data_folder(parent), user_data.resolve())

    def test_read_state_file_uses_vortex_cli_get_for_both_root_hives(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            user_data = root / "custom-profile"
            user_data.mkdir()
            (user_data / "state.v2").write_bytes(b"duckdb-placeholder")
            executable = root / "Vortex.exe"
            executable.write_bytes(b"not-executed-in-test")
            calls = []
            payloads = {
                "persistent": {
                    "mods": {"skyrimse": {"Example-1.0": {"id": "Example-1.0"}}},
                    "profiles": {"profile-1": {"gameId": "skyrimse"}},
                },
                "settings": {"gameMode": {"current": "skyrimse"}},
                "session": {"mods": {"changes": [1]}},
                "app": {"version": "2.12.0"},
            }

            def fake_runner(command, **kwargs):
                calls.append((list(command), kwargs))
                return SimpleNamespace(returncode=0, stdout=cli_output(payloads), stderr="")

            logger = logging.getLogger("test.vortex-file-backed-state")
            with patch.dict(os.environ, {"APPDATA": str(root / "AppData")}):
                state = vortex_cli.read_vortex_state_via_cli(
                    user_data, logger, executable=executable, runner=fake_runner,
                )

            self.assertEqual(state["persistent"]["mods"]["skyrimse"]["Example-1.0"]["id"], "Example-1.0")
            self.assertEqual(state["settings"]["gameMode"]["current"], "skyrimse")
            self.assertEqual(state["session"]["mods"]["changes"], [1])
            self.assertEqual(state["app"]["version"], "2.12.0")
            self.assertEqual(calls[0][0][1:], [
                "--user-data", str(user_data.resolve()),
                "--get", "persistent", "--get", "settings", "--get", "session", "--get", "app",
            ])
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1]["encoding"], "utf-8")

    def test_cli_merge_preflight_creates_fresh_json_base_from_file_backed_state(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            user_data = root / "profile"
            user_data.mkdir()
            (user_data / "state.v2").write_bytes(b"duckdb-placeholder")
            executable = root / "Vortex.exe"
            executable.write_bytes(b"not-executed-in-test")
            payloads = {
                "persistent": {"mods": {"skyrimse": {"A": {"id": "A"}}}},
                "settings": {"gameMode": {"current": "skyrimse"}},
            }

            def fake_runner(command, **kwargs):
                return SimpleNamespace(returncode=0, stdout=cli_output(payloads), stderr="")

            preflight = vortex_cli.create_bridge_vortex_cli_merge_preflight(
                user_data, root / "snapshots", logging.getLogger("test.vortex-file-preflight"),
                vortex_executable=executable, runner=fake_runner,
            )

            self.assertIsNotNone(preflight)
            self.assertEqual(preflight.snapshot.kind, "bridge-generated-vortex-cli-json")
            self.assertTrue(preflight.snapshot.path.is_file())
            self.assertEqual(preflight.state["persistent"]["mods"], {"skyrimse": {"A": {"id": "A"}}})
            self.assertEqual(preflight.state["settings"]["gameMode"]["current"], "skyrimse")

    def test_state_file_backup_and_restore_includes_wal_sidecar(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            live = root / "profile" / "state.v2"
            live.parent.mkdir()
            live.write_bytes(b"original-state")
            Path(str(live) + ".wal").write_bytes(b"original-wal")
            Path(str(live) + ".tmp").write_bytes(b"temporary-write")
            backup = root / "backup" / "state.v2"

            copied = vortex_direct._copy_vortex_state_database(live, backup)
            self.assertEqual(set(copied), {"state.v2", "state.v2.wal", "state.v2.tmp"})

            live.write_bytes(b"changed-state")
            Path(str(live) + ".wal").write_bytes(b"changed-wal")
            Path(str(live) + ".tmp").unlink()
            vortex_direct._restore_vortex_state_database_backup(backup, live)

            self.assertEqual(live.read_bytes(), b"original-state")
            self.assertEqual(Path(str(live) + ".wal").read_bytes(), b"original-wal")
            self.assertEqual(Path(str(live) + ".tmp").read_bytes(), b"temporary-write")

    def test_stability_fingerprint_tracks_database_file_and_wal(self):
        with tempfile.TemporaryDirectory() as temporary:
            state_file = Path(temporary) / "state.v2"
            state_file.write_bytes(b"database")
            wal_file = Path(str(state_file) + ".wal")
            wal_file.write_bytes(b"wal")
            tmp_file = Path(str(state_file) + ".tmp")
            tmp_file.write_bytes(b"tmp")

            stable = vortex_cli._leveldb_fingerprint(state_file)
            activity = vortex_cli._leveldb_activity_fingerprint(state_file)
            self.assertEqual({name for name, _size, _mtime in stable}, {"state.v2", "state.v2.wal"})
            self.assertEqual({name for name, _size, _mtime in activity}, {"state.v2", "state.v2.wal", "state.v2.tmp"})

    def test_file_backed_cli_source_scan_fingerprint_tracks_live_database_not_json_snapshot(self):
        from types import SimpleNamespace
        from mo2_vortex_bridge.transfer_gui import _vortex_source_fingerprint

        with tempfile.TemporaryDirectory() as temporary:
            user_data = Path(temporary)
            state_file = user_data / "state.v2"
            state_file.write_bytes(b"database")
            Path(str(state_file) + ".wal").write_bytes(b"wal")
            snapshot_path = user_data / "bridge-export.json"
            snapshot_path.write_text('{"persistent":{},"settings":{}}', encoding="utf-8")
            snapshot = SimpleNamespace(kind="bridge-generated-vortex-cli-json", path=snapshot_path)

            fingerprint = _vortex_source_fingerprint(user_data, "cli_merge", snapshot)
            self.assertEqual(fingerprint[0], "vortex-state-file")
            self.assertEqual(fingerprint[1], str(state_file.resolve()))
            self.assertEqual({row[0] for row in fingerprint[2]}, {"state.v2", "state.v2.wal"})


if __name__ == "__main__":
    unittest.main()

class VortexFileBackedBackupTests(unittest.TestCase):
    def test_manager_backup_roots_include_file_state_database_and_existing_sidecars(self):
        from mo2_vortex_bridge import backup_manager

        with tempfile.TemporaryDirectory() as temporary:
            user_data = Path(temporary) / "profile"
            user_data.mkdir()
            (user_data / "state.v2").write_bytes(b"database")
            Path(str(user_data / "state.v2") + ".wal").write_bytes(b"wal")
            Path(str(user_data / "state.v2") + ".tmp").write_bytes(b"tmp")

            live_state = {
                "persistent": {"mods": {"skyrimse": {}}, "profiles": {}},
                "settings": {"mods": {"installPath": {}}},
            }
            with patch.object(backup_manager, "_read_live_vortex_state", return_value=live_state):
                roots = backup_manager._roots_for_manager(
                    "Vortex", user_data, logging.getLogger("test.vortex-file-backed-backup"),
                )
            primary = next(item for item in roots if item.get("primary"))
            self.assertEqual(set(primary["include_paths"]), {
                "state.v2", "state.v2.wal", "state.v2.tmp",
            })
            copied_files = {
                path.name for path in backup_manager._iter_files(
                    user_data, "Vortex", root_spec=primary,
                )
            }
            self.assertTrue({"state.v2", "state.v2.wal", "state.v2.tmp"}.issubset(copied_files))
            self.assertNotIn("state.v2.wal", primary["preserve_existing"])
            self.assertNotIn("state.v2.tmp", primary["preserve_existing"])
