# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""The MCP server is tested through its real protocol and real child process."""
from __future__ import annotations

import importlib
import json
import zipfile
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

from mo2_vortex_bridge import mcp_server
from mo2_vortex_bridge.bundle import create_bundle
from mo2_vortex_bridge.companion import _manifest_base
from mo2_vortex_bridge.dependency_setup import add_dependency_directory_to_path
from mo2_vortex_bridge.headless_run import Answers, HeadlessRunError, build_selection, require_inside
from mo2_vortex_bridge.vortex_direct import find_running_mod_managers

GAME = "skyrimse"
SOURCE = Path(mcp_server.__file__).resolve().parents[1]


def make_mo2(root: Path, profile: str, mods: tuple[str, ...] = ("Core Mod", "Patch Mod")) -> Path:
    folder = root / "profiles" / profile
    folder.mkdir(parents=True)
    (root / "downloads").mkdir()
    (root / "overwrite").mkdir()
    (root / "ModOrganizer.ini").write_text(
        f"[General]\ngameName=Skyrim Special Edition\nselected_profile=@ByteArray({profile})\n", encoding="utf-8")
    # MO2 lists the highest priority first.
    (folder / "modlist.txt").write_text("".join(f"+{name}\n" for name in reversed(mods)), encoding="utf-8")
    (folder / "plugins.txt").write_text("", encoding="utf-8")
    (folder / "loadorder.txt").write_text("", encoding="utf-8")
    (folder / "settings.ini").write_text("[General]\nLocalSaves=false\nLocalSettings=false\n", encoding="utf-8")
    for index, name in enumerate(mods):
        mod = root / "mods" / name
        mod.mkdir(parents=True)
        (mod / "shared.txt").write_text(name, encoding="utf-8")
        (mod / "meta.ini").write_text(
            f"[General]\nmodid={100 + index}\nversion=1.0\ninstallationFile={name}-{100 + index}.7z\n"
            f"[installedFiles]\nsize=1\n1\\modid={100 + index}\n1\\fileid={1000 + index}\n", encoding="utf-8")
    return root


# Used when the optional LevelDB package is missing: same interface, one JSON file.
STAND_IN = '''
import json, pathlib
class Error(Exception): pass
class DB:
    def __init__(self, name, create_if_missing=False, **_options):
        self.folder = pathlib.Path(name)
        self.path = self.folder / "MANIFEST-000001"
        if not self.path.is_file():
            if not create_if_missing:
                raise Error("missing database")
            self.folder.mkdir(parents=True, exist_ok=True)
            self.path.write_text("{}", encoding="utf-8")
            (self.folder / "CURRENT").write_text("MANIFEST-000001\\n", encoding="utf-8")
        self.rows = {k.encode(): v.encode() for k, v in json.loads(self.path.read_text("utf-8")).items()}
        self.closed = False
    def _save(self):
        self.path.write_text(json.dumps({k.decode(): v.decode() for k, v in self.rows.items()}), "utf-8")
    def get(self, key, default=None, **_options): return self.rows.get(key, default)
    def put(self, key, value, **_options): self.rows[key] = value; self._save()
    def delete(self, key, **_options): self.rows.pop(key, None); self._save()
    def iterator(self, prefix=b"", **_options):
        return iter(sorted((k, v) for k, v in self.rows.items() if k.startswith(prefix or b"")))
    __iter__ = iterator
    def write_batch(self, **_options): return Batch(self)
    def close(self): self.closed = True
class Batch:
    def __init__(self, db): self.db, self.changes = db, []
    def put(self, key, value): self.changes.append((key, value))
    def delete(self, key): self.changes.append((key, None))
    def write(self):
        for key, value in self.changes:
            self.db.rows.pop(key, None) if value is None else self.db.rows.__setitem__(key, value)
        self.changes = []
        self.db._save()
    def clear(self): self.changes = []
    def __enter__(self): return self
    def __exit__(self, kind, *_rest):
        if kind is None: self.write()
'''


class Client:
    """Minimal MCP client."""

    def __init__(self, root: Path, *extra_paths: Path) -> None:
        environment = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, (SOURCE, *extra_paths)))}
        self.process = subprocess.Popen(
            [sys.executable, "-m", "mo2_vortex_bridge.mcp_server", "--test-root", str(root)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", env=environment)
        self.number = 0
        self.received = 0

    def request(self, method: str, **params) -> dict:
        self.number += 1
        self.process.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "id": self.number, "method": method, "params": params}) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        self.received += len(line)
        answer = json.loads(line)
        assert answer["id"] == self.number, answer
        return answer

    def tool(self, tool_name: str, **arguments) -> tuple[str, bool]:
        result = self.request("tools/call", name=tool_name, arguments=arguments)["result"]
        return result["content"][0]["text"], result["isError"]

    def run(self, **arguments) -> tuple[str, bool]:
        text, failed = self.tool("mmt_run", **arguments)
        while text.startswith("Status: running"):
            text, failed = self.tool("mmt_result")
        return text, failed

    def close(self) -> None:
        self.process.stdin.close()
        self.process.wait(timeout=30)
        self.process.stdout.close()


class ServerTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "test root"
        self.root.mkdir()
        self.start_client()

    def start_client(self, *extra_paths: Path):
        self.client = Client(self.root, *extra_paths)
        self.addCleanup(self.client.close)

    def skip_if_manager_is_open(self):
        running = find_running_mod_managers()
        if running:
            self.skipTest(f"{', '.join(running)} is open; MMT refuses transfers while it runs")


class ProtocolTests(ServerTestCase):
    def test_handshake_and_small_tool_list(self):
        answer = self.client.request("initialize", protocolVersion="2025-03-26", capabilities={}, clientInfo={})
        self.assertEqual(answer["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(self.client.request("ping")["result"], {})
        tools = self.client.request("tools/list")["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], ["mmt_run", "mmt_result", "mmt_read_log", "mmt_cancel"])
        self.assertLess(len(json.dumps(tools)), 5_000, "the tool list costs context in every session")
        self.assertEqual(self.client.request("nope")["error"]["code"], -32601)

    def test_paths_outside_the_test_root_are_refused(self):
        make_mo2(self.root / "source", "Src")
        outside = make_mo2(self.root.parent / "real MO2", "Real")
        text, failed = self.client.run(operation="transfer", source="source", target=str(outside))
        self.assertTrue(failed)
        self.assertIn("outside the test root", text)
        self.assertEqual([item.name for item in (outside / "profiles").iterdir()], ["Real"])

    def test_mo2_copy_that_points_to_real_mods_is_refused(self):
        make_mo2(self.root / "source", "Src")
        target = make_mo2(self.root / "target", "Dst")
        real_mods = self.root.parent / "real mods"
        real_mods.mkdir()
        with (target / "ModOrganizer.ini").open("a", encoding="utf-8") as handle:
            handle.write(f"[Settings]\nmod_directory={real_mods.as_posix()}\n")
        text, failed = self.client.run(operation="transfer", source="source", target="target")
        self.assertTrue(failed)
        self.assertIn("MO2 mods folder is outside", text)


class TransferTests(ServerTestCase):
    def setUp(self):
        super().setUp()
        self.skip_if_manager_is_open()
        make_mo2(self.root / "source", "Src")
        make_mo2(self.root / "target", "Dst")

    def test_run_returns_only_the_summary_and_other_logs_on_request(self):
        text, failed = self.client.run(
            operation="transfer", source="source", target="target", target_profile="Imported")
        self.assertFalse(failed, text)
        self.assertRegex(text, r"Status: (success|completed_with_warnings)")
        self.assertTrue((self.root / "target" / "profiles" / "Imported" / "modlist.txt").is_file())
        self.assertNotIn(" INFO ", text)
        self.assertLess(len(text), mcp_server.SUMMARY_CHARS + 500)
        on_disk = sum(item.stat().st_size for item in (self.root / "logs").rglob("*.log"))
        self.assertLess(self.client.received, on_disk, "the answer must be smaller than the logs")

        found, failed = self.client.tool(
            "mmt_read_log", log="application.log", search="run started", max_lines=5)
        self.assertFalse(failed)
        self.assertIn("1 matching", found)
        self.assertIn("Run started", found)
        unknown, failed = self.client.tool("mmt_read_log", log="..\\..\\source\\ModOrganizer.ini")
        self.assertTrue(failed)
        self.assertIn("Available:", unknown)

    def test_existing_profile_needs_overwrite_and_wrong_names_are_listed(self):
        text, failed = self.client.run(
            operation="transfer", source="source", target="target", target_profile="Dst")
        self.assertTrue(failed)
        self.assertIn("already exists", text)
        text, failed = self.client.run(
            operation="transfer", source="source", target="target", source_profile="Typo")
        self.assertTrue(failed)
        self.assertIn("Available: Src", text)

    def test_run_can_be_cancelled(self):
        # The child imports for a while, so this request always arrives in time.
        self.client.tool("mmt_run", operation="transfer", source="source", target="target",
                         target_profile="Imported", wait_seconds=0)
        text, _failed = self.client.tool("mmt_cancel")
        self.assertIn("Cancellation requested", text)
        text, _failed = self.client.tool("mmt_result")
        self.assertRegex(text, r"Status: cancelled")
        self.assertFalse((self.root / "target" / "profiles" / "Imported").exists())


class VortexDatabaseTests(ServerTestCase):
    """Uses real LevelDB when the optional package is installed, else the stand-in."""

    def setUp(self):
        super().setUp()
        self.skip_if_manager_is_open()
        add_dependency_directory_to_path()
        try:
            self.leveldb = importlib.import_module("plyvel_next")
        except ImportError:
            packages = self.root.parent / "packages"
            packages.mkdir()
            (packages / "plyvel_next.py").write_text(STAND_IN, encoding="utf-8")
            self.leveldb = types.ModuleType("plyvel_next")
            exec(STAND_IN, vars(self.leveldb))
            self.start_client(packages)
        make_mo2(self.root / "source", "Src")

    def make_vortex(self, **extra):
        (self.root / "vortex").mkdir()
        game = self.root / "game"
        game.mkdir()
        rows = {
            f"settings###gameMode###discovered###{GAME}###path": str(game),
            "settings###interface###profilesVisible": True,
            "persistent###profiles###first###id": "first",
            "persistent###profiles###first###gameId": GAME,
            "persistent###profiles###first###name": "First", **extra,
        }
        self.write(rows)

    def database(self, **options):
        return self.leveldb.DB(str(self.root / "vortex" / "state.v2"), **options)

    def write(self, rows):
        database = self.database(create_if_missing=True)
        for key, value in rows.items():
            database.put(key.encode(), json.dumps(value).encode())
        database.close()

    def rules(self):
        database = self.database()
        try:
            return [rule for key, value in database.iterator()
                    if key.startswith(b"persistent###mods###") and key.endswith(b"###rules")
                    for rule in json.loads(value)]
        finally:
            database.close()

    def test_mo2_to_vortex_writes_the_global_order_rule(self):
        self.make_vortex()
        text, failed = self.client.run(
            operation="transfer", source="source", target="vortex", target_profile="Imported",
            include_mod_files=True)
        self.assertFalse(failed, text)
        self.assertRegex(text, r"Status: (success|completed_with_warnings)")
        marked = [rule for rule in self.rules() if (rule.get("extra") or {}).get("mmtOrigin")]
        self.assertEqual([rule["type"] for rule in marked], ["after"], text)

    def make_collection(self, suffix=".7z", size=None, categories=()) -> Path:
        manifest = _manifest_base(GAME, GAME, "mo2", "Test Profile", "test")
        manifest["mods"] = [{
            "id": f"mod-{index}", "name": name, "version": "1.0",
            "archive": {"fileName": f"{name}-{100 + index}{suffix}", "format": suffix[1:], "sizeBytes": size},
            "identifiers": {"nexusModId": 100 + index, "nexusFileId": 1000 + index, "other": {}},
            "source": {"kind": "nexus"},
            "categories": [{"id": categories[index], "name": None}] if categories else [],
            "metadata": {"author": f"Author {index}", "uploader": f"Uploader {index}"},
            "extensions": {"vortex": {"vortexModKey": f"mod-{index}", "modRules": [
                {"type": "before", "reference": {"id": "mod-1", "idHint": "mod-1"}}] if index == 0 else []}},
        } for index, name in enumerate(("Core Mod", "Patch Mod"))]
        manifest["profiles"] = [{
            "id": "p", "name": "Test Profile", "manager": "mo2", "gameDomain": GAME,
            "mods": [{"modRef": f"mod-{index}", "enabled": True, "priority": index} for index in range(2)],
            "extensions": {"vortexCollection": {"origin": "vortex-profile", "rules": []}},
        }]
        manifest["extensions"] = {"vortexCollection": {"origin": "vortex-profile", "rules": []}}
        path = self.root / "collection.json"
        create_bundle(path, manifest, text_format=True)
        return path

    def test_collection_import_and_overwrite_question(self):
        self.make_vortex()
        self.make_collection()
        arguments = {"operation": "collection_import", "source": "collection.json", "target": "vortex",
                     "target_profile": "First", "collection_name": "Mine"}
        text, failed = self.client.run(**arguments)
        self.assertFalse(failed, text)
        self.assertIn("Operation: collection-import", text)
        self.assertRegex(text, r"Status: (success|completed_with_warnings)")
        self.assertEqual(len(list((self.root / "vortex" / GAME / "mods").glob("*/collection.json"))), 1)
        text, _failed = self.client.run(**arguments)
        self.assertIn("Status: cancelled", text, "an existing Collection must not be replaced silently")
        text, _failed = self.client.run(**arguments, overwrite=True)
        self.assertRegex(text, r"Status: (success|completed_with_warnings)")

    def test_members_that_are_not_installed_show_their_version_and_credits(self):
        """Vortex reads versionMatch of a downloaded member and ``extra`` of a missing one."""
        download = "persistent###downloads###files###dl"
        self.make_vortex(**{
            f"{download}###state": "finished", f"{download}###game": [GAME], f"{download}###size": 4,
            f"{download}###localPath": "Core Mod-100.7z", f"{download}###fileMD5": "a" * 32,
            f"{download}###modInfo###source": "nexus",
            f"{download}###modInfo###meta###fileVersion": "1.0",
            f"{download}###modInfo###meta###fileName": "Core Mod-100.7z",
            f"{download}###modInfo###meta###logicalFileName": "Core Mod",
            f"{download}###modInfo###meta###details###modId": "100",
            f"{download}###modInfo###meta###details###fileId": "1000",
            f"{download}###modInfo###nexus###ids###modId": 100,
            f"{download}###modInfo###nexus###ids###fileId": 1000,
            # Vortex named this archive differently, but it is the file of the second member.
            f"{download}2###state": "finished", f"{download}2###game": [GAME], f"{download}2###size": 9,
            f"{download}2###localPath": "Patch 101 1.0 2026-09-24.7z",
            f"{download}2###modInfo###nexus###ids###modId": 101,
            f"{download}2###modInfo###nexus###ids###fileId": 1001,
            # Another file of the same mod page; Vortex has read its uploader from Nexus.
            f"{download}3###state": "finished", f"{download}3###game": [GAME], f"{download}3###size": 8,
            f"{download}3###localPath": "Patch old.7z",
            f"{download}3###modInfo###nexus###ids###modId": 101,
            f"{download}3###modInfo###nexus###ids###fileId": 7,
            f"{download}3###modInfo###nexus###modInfo###uploaded_by": "Uploader 1",
            f"{download}3###modInfo###nexus###modInfo###user###name": "Uploader 1",
            f"{download}3###modInfo###nexus###modInfo###user###member_id": 55,
            f"persistent###categories###{GAME}###26###name": "Body",
            f"persistent###categories###{GAME}###26###order": 0,
        })
        downloads = self.root / "vortex" / "downloads" / GAME
        downloads.mkdir(parents=True)
        (downloads / "Core Mod-100.7z").write_bytes(b"data")
        # The ID forms of older exports: a known one and an unknown one.
        self.make_collection(size=4, categories=(26, "77,1704"))
        text, failed = self.client.run(operation="collection_import", source="collection.json", target="vortex",
                                       target_profile="First", collection_name="Mine")
        self.assertFalse(failed, text)
        rules = [rule for rule in self.rules() if rule["type"] == "requires"]
        self.assertEqual([rule["reference"].get("archiveId") for rule in rules], ["dl", None], rules)
        for index, rule in enumerate(rules):
            self.assertEqual(
                {key: rule["reference"]["repo"][key] for key in ("repository", "gameId", "modId", "fileId")},
                {"repository": "nexus", "gameId": ("skyrimspecialedition", GAME)[index], "modId": str(100 + index),
                 "fileId": str(1000 + index)}, "without the game Vortex checks dependencies forever")
            self.assertEqual(rule["reference"]["versionMatch"], "1.0", "the version as the source wrote it")
            self.assertEqual({key: rule["extra"][key] for key in ("author", "uploader", "version")},
                             {"author": f"Author {index}", "uploader": f"Uploader {index}", "version": "1.0"})
        document = json.loads(next((self.root / "vortex" / GAME / "mods").glob("*/collection.json")).read_text("utf-8"))
        self.assertEqual([mod["author"] for mod in document["mods"]], ["Author 0", "Author 1"])
        self.assertEqual([mod["details"] for mod in document["mods"]],
                         [{"type": "", "category": "Body"}, {"type": ""}])
        self.assertEqual([rule["extra"].get("category") for rule in rules], ["Body", None])
        self.assertFalse([rule for rule in rules if "type" in rule["extra"]])
        database = self.database()
        try:
            rows = {key.decode(): json.loads(value) for key, value in database.iterator()}
        finally:
            database.close()
        shown = f"{download}###modInfo###nexus###modInfo"
        self.assertEqual([rows.get(f"{shown}###{key}") for key in ("author", "uploaded_by", "user###name")],
                         ["Author 0", "Uploader 0", "Uploader 0"])
        self.assertNotIn(f"{shown}###user###id", rows, "no local record knows this uploader's ID")
        self.assertEqual([rule["extra"].get("uploaderId") for rule in rules], [None, 55])
        shown = f"{download}2###modInfo###nexus###modInfo"
        self.assertEqual(
            [rows.get(f"{shown}###{key}") for key in
             ("author", "uploaded_by", "user###name", "user###id", "user###member_id", "uploaded_users_profile_url")],
            ["Author 1", "Uploader 1", "Uploader 1", 55, 55, "https://www.nexusmods.com/users/55"])
        self.assertNotIn(f"{download}3###modInfo###nexus###modInfo###author", rows, "not the file of a member")
        self.assertEqual(rows[f"{download}###modInfo###nexus###ids###modId"], 100)
        self.assertEqual(rows[f"{download}###localPath"], "Core Mod-100.7z")

    def test_native_collection_installs_missing_mods_from_their_archives(self):
        self.make_vortex()
        source = self.make_collection(".zip")
        downloads = self.root / "vortex" / "downloads" / GAME
        downloads.mkdir(parents=True)
        with zipfile.ZipFile(downloads / "Core Mod-100.zip", "w") as archive:
            archive.writestr("Data/core.esp", b"plugin")
        job = self.root / "job.json"
        job.write_text(json.dumps({
            "operation": "collection_import", "test_root": str(self.root), "source": str(source),
            "target": str(self.root / "vortex"), "target_profile": "First", "collection_name": "Mine",
            "downloads": str(downloads), "archive_file_installer": True, "dependencies": str(Path(self.leveldb.__file__).parent.parent)
            if getattr(self.leveldb, "__file__", None) else str(self.root.parent / "packages"),
        }), encoding="utf-8")
        # A closed stdin would cancel the run.
        with subprocess.Popen([sys.executable, "-m", "mo2_vortex_bridge.headless_run", str(job)],
                              stdin=subprocess.PIPE) as run:
            run.wait(180)
        outcome = json.loads(job.with_suffix(".outcome").read_text(encoding="utf-8"))
        self.assertEqual(outcome["status"], "completed", outcome)
        mods = self.root / "vortex" / GAME / "mods"
        installed = [path for path in mods.rglob("core.esp")]
        self.assertEqual([path.read_bytes() for path in installed], [b"plugin"])
        member = installed[0].relative_to(mods).parts[0]
        self.assertEqual(len(list(mods.glob("*/collection.json"))), 1)
        database = self.database()
        try:
            rows = {key.decode(): json.loads(value) for key, value in database.iterator()}
        finally:
            database.close()
        self.assertTrue(rows[f"persistent###profiles###first###modState###{member}###enabled"])
        self.assertEqual(rows[f"persistent###mods###{GAME}###{member}###attributes###uploader"], "Uploader 0")
        collection = next(key.rsplit("###", 1)[0] for key, value in rows.items()
                          if key.endswith("###type") and value == "collection")
        members = [rule["reference"].get("id") for rule in rows[f"{collection}###rules"] if rule["type"] == "requires"]
        self.assertEqual(members.count(member), 1)
        self.assertEqual(len(members), 2, "the mod without an archive stays an open member")
        manifest = json.loads(next(mods.glob("*/collection.json")).read_text(encoding="utf-8"))
        self.assertEqual({mod["name"] for mod in manifest["mods"]}, {"Core Mod", "Patch Mod"})

    def test_collection_import_into_a_new_vortex_profile(self):
        self.make_vortex()
        self.make_collection()
        text, failed = self.client.run(
            operation="collection_import", source="collection.json", target="vortex",
            target_profile="Second", as_collection=False)
        self.assertFalse(failed, text)
        self.assertRegex(text, r"Status: (success|completed_with_warnings)")
        database = self.database()
        try:
            names = [json.loads(value) for key, value in database.iterator()
                     if key.startswith(b"persistent###profiles###") and key.endswith(b"###name")]
        finally:
            database.close()
        self.assertCountEqual(names, ["First", "Second"])

    def test_collection_import_into_mo2(self):
        self.make_collection()
        make_mo2(self.root / "target", "Dst")
        text, failed = self.client.run(
            operation="collection_import", source="collection.json", target="target", target_profile="New")
        self.assertFalse(failed, text)
        self.assertRegex(text, r"Status: (success|completed_with_warnings)")
        self.assertTrue((self.root / "target" / "profiles" / "New" / "modlist.txt").is_file())

    def test_copied_database_with_real_staging_folder_is_refused(self):
        real = self.root.parent / "real staging"
        self.make_vortex(**{f"settings###mods###installPath###{GAME}": str(real)})
        text, failed = self.client.run(operation="transfer", source="source", target="vortex")
        self.assertTrue(failed)
        self.assertIn("Vortex staging folder is outside", text)
        self.assertFalse(real.exists())


class LimitTests(unittest.TestCase):
    def runner(self, lines: list[str]):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        run = Path(temporary.name) / "logs" / "1_run"
        run.mkdir(parents=True)
        (run / "summary.log").write_text("\n".join(["Status: failed", *lines]), encoding="utf-8")
        (run / "debug.log").write_text("\n".join(lines), encoding="utf-8")
        return mcp_server.TestRunner(Path(temporary.name))

    def test_huge_logs_stay_small(self):
        runner = self.runner([f"{number} " + "x" * 5_000 for number in range(3_000)])
        summary = runner.result({})
        self.assertLess(len(summary), mcp_server.SUMMARY_CHARS + 500)
        self.assertIn("Status: failed", summary)
        self.assertIn("more line(s) not shown", summary)
        part = runner.read_log({"log": "debug.log", "max_lines": 200})
        self.assertLess(len(part), mcp_server.LOG_CHARS + 500)

    def test_repeated_warnings_are_counted_but_errors_are_all_kept(self):
        def line(level: str, text: str) -> str:
            return f"2026-12-24T10:00:00+0100 {level} [mvtb.x] [part=mo2_vortex_bridge/a.py::f:L1] {text}"

        summary = self.runner([
            *(line("WARNING", f"Could not read source archive {number}") for number in range(300)),
            line("WARNING", "Another problem"),
            *(line("ERROR", f"Could not write the target file {number}") for number in range(3)),
        ]).result({})
        self.assertEqual(summary.count("Could not read source archive"), 2)
        self.assertIn("archive 1  (+298 similar)", summary)
        self.assertIn("Another problem", summary)
        self.assertEqual(summary.count("ERROR a.py::f:L1: Could not write"), 3)

    def test_default_shows_the_end_and_search_the_first_hits(self):
        runner = self.runner([f"line {number}" for number in range(1, 101)])
        self.assertTrue(runner.read_log({"log": "debug.log", "max_lines": 2}).endswith("99: line 99\n100: line 100"))
        found = runner.read_log({"log": "debug.log", "search": "LINE 1", "max_lines": 2})
        self.assertIn("12 matching", found)
        self.assertTrue(found.endswith("1: line 1\n10: line 10"))

    def test_game_folder_options_cannot_be_enabled(self):
        self.assertFalse(build_selection({})["save_games"])
        with self.assertRaises(HeadlessRunError):
            build_selection({"selection": {"game_settings": True}})
        with self.assertRaises(HeadlessRunError):
            build_selection({"selection": {"typo": True}})

    def test_sibling_folder_with_the_same_prefix_is_outside(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve() / "test"
            with self.assertRaises(HeadlessRunError):
                require_inside(Path(temporary) / "test-real", root, "x")

    def test_unknown_questions_never_block_a_run(self):
        event = threading.Event()
        Answers(False).put(("some-new-question", {}, event, {}))
        self.assertTrue(event.is_set())
        response: dict = {}
        Answers(False).put(("confirmation-request", "transfer_confirm_title", "", event, response))
        self.assertFalse(response["accepted"])


if __name__ == "__main__":
    unittest.main()
