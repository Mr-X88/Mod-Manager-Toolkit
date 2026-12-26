"""Regression tests for the r066 runtime crashes and the Collection JSON import."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import ast
import builtins
import dis
import importlib.util
import json
import logging
import os
import queue
import shutil
import subprocess
import symtable
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from mo2_vortex_bridge import collection_transfer, gui, mo2_archive_installer, transfer, transfer_gui
from mo2_vortex_bridge import plugin_order_adapters, vortex_archive_installer
from mo2_vortex_bridge.archive_queue_control import cancel_request_path, request_queue_cancellation
from mo2_vortex_bridge.bundle import read_bundle_contents
from mo2_vortex_bridge.profile_data import (
    MO2_PRIORITY_MEMBER, profile_data_metadata, read_mo2_priority_snapshot,
    validate_profile_payload_members, write_profile_payload_to_vortex,
)
from mo2_vortex_bridge.selection import DEFAULT_SELECTION
from mo2_vortex_bridge.worker_runtime import OperationCancelled

PACKAGE = Path(transfer.__file__).parent
MO2_PLUGIN = PACKAGE / "data" / "mo2_plugin" / "MVTBArchiveInstaller" / "plugin.py"
LOGGER = logging.getLogger("critical-regressions")
MODS = ("Alpha", "Beta", "Gamma")

KNOWN_DEAD_NAMES: set[tuple[str, str]] = set()


def make_mo2_instance(root: Path, profile: str) -> Path:
    profile_dir = root / "profiles" / profile
    profile_dir.mkdir(parents=True)
    (root / "downloads").mkdir()
    (root / "ModOrganizer.ini").write_text(
        f"[General]\ngameName=Skyrim Special Edition\nselected_profile=@ByteArray({profile})\n", encoding="utf-8")
    (profile_dir / "modlist.txt").write_text("".join(f"+{name}\n" for name in MODS), encoding="utf-8")
    (profile_dir / "settings.ini").write_text("[General]\nLocalSaves=false\nLocalSettings=false\n", encoding="utf-8")
    (profile_dir / "plugins.txt").write_text("*A.esp\n", encoding="utf-8")
    (profile_dir / "loadorder.txt").write_text("A.esp\n", encoding="utf-8")
    for index, name in enumerate(MODS):
        folder = root / "mods" / name
        folder.mkdir(parents=True)
        (folder / "file.txt").write_text(name, encoding="utf-8")
        (folder / "meta.ini").write_text(
            f"[General]\nmodid={100 + index}\nversion=1.0\ninstallationFile={name}-{100 + index}.7z\n"
            f"[installedFiles]\nsize=1\n1\\modid={100 + index}\n1\\fileid={1000 + index}\n", encoding="utf-8")
    return root


def undefined_globals(path: Path) -> set[str]:
    """Return global names that a module reads but never defines."""
    source = path.read_text(encoding="utf-8")
    defined = set(vars(builtins)) | {
        "__file__", "__name__", "__doc__", "__package__", "__spec__", "__path__", "__annotations__",
    }

    def collect(table: symtable.SymbolTable) -> None:
        for symbol in table.get_symbols():
            if (table.get_type() == "module" or symbol.is_declared_global()) and (
                    symbol.is_assigned() or symbol.is_imported() or symbol.is_namespace()):
                defined.add(symbol.get_name())
        for child in table.get_children():
            collect(child)

    collect(symtable.symtable(source, str(path), "exec"))
    used: set[str] = set()

    def visit(code: types.CodeType) -> None:
        used.update(item.argval for item in dis.get_instructions(code)
                    if item.opname in {"LOAD_GLOBAL", "LOAD_NAME"})
        for constant in code.co_consts:
            if isinstance(constant, types.CodeType):
                visit(constant)

    visit(compile(source, str(path), "exec"))
    # Class bodies read their own attributes with LOAD_NAME.
    def class_names(table: symtable.SymbolTable) -> None:
        if table.get_type() == "class":
            defined.update(symbol.get_name() for symbol in table.get_symbols() if symbol.is_assigned())
        for child in table.get_children():
            class_names(child)

    class_names(symtable.symtable(source, str(path), "exec"))
    return {name for name in used - defined if not name.startswith("__")}


class UndefinedNameTests(unittest.TestCase):
    def test_no_module_reads_an_undefined_global(self):
        found = {
            (path.relative_to(PACKAGE).as_posix(), name)
            for path in PACKAGE.rglob("*.py") for name in undefined_globals(path)
        }
        self.assertEqual(found - KNOWN_DEAD_NAMES, set())


def shadowing_imports(path: Path) -> list[tuple[str, str, str]]:
    """Find module-level names that a function imports again inside a nested block.

    Python then treats the name as local in the whole function, so any other
    branch that reads it raises UnboundLocalError.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    module_names = {
        alias.asname or alias.name for node in tree.body
        if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names
    }
    functions = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)

    def own_nodes(node):
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, functions):
                yield child
                yield from own_nodes(child)

    found = []
    for function in ast.walk(tree):
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        top_level = {alias.asname or alias.name for node in function.body
                     if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names}
        for block in own_nodes(function):
            for body in (getattr(block, field, None) for field in ("body", "orelse", "finalbody")):
                for statement in body if isinstance(body, list) else ():
                    if not isinstance(statement, (ast.Import, ast.ImportFrom)):
                        continue
                    inside = {id(node) for item in body for node in ast.walk(item)}
                    for name in {alias.asname or alias.name for alias in statement.names} & module_names - top_level:
                        if any(isinstance(node, ast.Name) and node.id == name and id(node) not in inside
                               for node in own_nodes(function)):
                            found.append((path.name, function.name, name))
    return found


class ShadowedImportTests(unittest.TestCase):
    def test_no_nested_import_hides_a_module_level_name(self):
        found = [item for path in PACKAGE.rglob("*.py") for item in shadowing_imports(path)]
        self.assertEqual(found, [])


class ProfileTransferWorkerTests(unittest.TestCase):
    """Run the real worker function for MO2 -> MO2 with a headless dialog."""

    def run_worker(self, root: Path, **extra_options):
        source = make_mo2_instance(root / "source", "Src")
        target = make_mo2_instance(root / "target", "Dst")
        kinds: list[str] = []
        messages: list[tuple] = []

        class Messages(queue.Queue):
            def put(self, item, *args, **kwargs):  # answers dialogs like the Tk thread would
                messages.append(item)
                kinds.append(item[0])
                if item[0] == "archive_preflight_request":
                    item[3]["accepted"] = True
                    item[2].set()
                elif item[0] == "mo2_fomod_plus_notice":
                    item[2].set()

        dialog = types.SimpleNamespace(
            messages=Messages(), project_root=root, _t=lambda key, **_values: key,
            parent_app=types.SimpleNamespace(_take_deferred_scan_logs=lambda: []),
        )
        selection = dict(DEFAULT_SELECTION)
        selection["mod_files"] = False
        options = {
            "source_manager": "MO2", "target_manager": "MO2", "source_path": source, "target_path": target,
            "source_profile": "Src", "target_profile": "Imported", "game_domain": "skyrimse",
            "downloads_dir": source / "downloads", "transfer_selection": selection,
            "auto_root_injector": False, "backup_before_transfer": False, **extra_options,
        }
        with mock.patch.object(transfer_gui, "ensure_mod_managers_closed"), \
                mock.patch.object(transfer_gui, "user_root_mod_list_root", return_value=root):
            transfer_gui.ProfileTransferDialog._transfer_worker(dialog, options)
        return target, kinds, messages

    def test_missing_fomod_plus_shows_the_notice_and_finishes_the_transfer(self):
        with tempfile.TemporaryDirectory() as temporary:
            target, kinds, messages = self.run_worker(Path(temporary))
            self.assertIn("mo2_fomod_plus_notice", kinds)
            self.assertTrue((target / "profiles" / "Imported" / "modlist.txt").is_file(), messages[-4:])

    def test_archive_installer_reaches_launch_and_wait_with_the_run_logger(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            real_import = transfer_gui.import_bundle_to_mo2_profile

            def import_with_queue(*args, **kwargs):
                kwargs["archive_file_installer"] = False
                result = real_import(*args, **kwargs)
                result.update(archivePreflightPlan={"enabled": True}, archiveInstallQueue=1,
                              archiveInstallQueuePath=str(root / "queue.json"))
                return result

            finished = {"finished": True, "jobs": []}
            with mock.patch.object(transfer_gui, "import_bundle_to_mo2_profile", import_with_queue), \
                    mock.patch.object(mo2_archive_installer, "launch_mo2_archive_queue") as launch, \
                    mock.patch.object(mo2_archive_installer, "wait_for_mo2_archive_queue", return_value=finished) as wait, \
                    mock.patch.object(mo2_archive_installer, "wait_for_mo2_to_close") as close, \
                    mock.patch.object(transfer, "finalize_mo2_archive_install_metadata",
                                      side_effect=lambda result, *_a, **_k: result) as finalize:
                _target, kinds, messages = self.run_worker(root, archive_file_installer=True)
            self.assertIn("archive_preflight_request", kinds)
            for call, position in ((launch, 2), (wait, 2), (close, 1)):
                call.assert_called_once()
                self.assertIsInstance(call.call_args.args[position], logging.Logger)
            finalize.assert_called_once()


class Mo2PluginQueueTests(unittest.TestCase):
    def load_plugin(self):
        class Base:
            def __init__(self, *_args, **_kwargs):
                pass

        mobase = types.ModuleType("mobase")
        mobase.__getattr__ = lambda name: type(name, (Base,), {})
        scheduled: list = []
        qtcore = types.ModuleType("PyQt6.QtCore")
        qtcore.QTimer = types.SimpleNamespace(singleShot=lambda _delay, callback: scheduled.append(callback))
        stubs = {"mobase": mobase, "PyQt6": types.ModuleType("PyQt6"), "PyQt6.QtCore": qtcore}
        spec = importlib.util.spec_from_file_location("mvtb_mo2_plugin_under_test", MO2_PLUGIN)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, stubs):
            spec.loader.exec_module(module)
        return module, scheduled

    def test_plugin_uses_the_same_folder_name_as_the_toolkit(self):
        module, _scheduled = self.load_plugin()
        self.assertEqual(module.PLUGIN_FOLDER, mo2_archive_installer.PLUGIN_FOLDER)

    def test_queue_written_by_the_toolkit_is_found_and_installed(self):
        module, scheduled = self.load_plugin()
        with tempfile.TemporaryDirectory() as temporary:
            root = make_mo2_instance(Path(temporary) / "mo2", "P")
            (root / "ModOrganizer.exe").write_bytes(b"stub")
            archive = root / "downloads" / "a.7z"
            archive.write_bytes(b"x")
            queue_file = Path(mo2_archive_installer.write_mo2_archive_queue(
                root, "P", [{"archivePath": str(archive), "modName": "A"}]))

            installed = mock.Mock()
            installed.name.return_value = "A"
            installed.comments.return_value = ""
            organizer = mock.Mock()
            organizer.pluginDataPath.return_value = str(root / "plugins" / "data")
            organizer.profilePath.return_value = str(root / "profiles" / "P")
            organizer.profileName.return_value = "P"
            seen = []

            plugin = module.MVTBArchiveInstaller()

            def install(path, _name):
                plugin.onInstallationStart(path, False, None)
                seen.append(plugin._current_job)
                return installed

            organizer.installMod.side_effect = install
            self.assertTrue(plugin.init(organizer))
            organizer.onUserInterfaceInitialized.call_args.args[0](None)
            for _step in range(20):
                if not scheduled:
                    break
                scheduled.pop(0)()
            result = json.loads(queue_file.read_text(encoding="utf-8"))
            self.assertEqual([job["status"] for job in result["jobs"]], ["completed"])
            self.assertTrue(result["finished"])
            self.assertIsNotNone(seen[0])

    def test_cancel_during_an_install_stops_the_remaining_jobs(self):
        module, scheduled = self.load_plugin()
        with tempfile.TemporaryDirectory() as temporary:
            root = make_mo2_instance(Path(temporary) / "mo2", "P")
            (root / "ModOrganizer.exe").write_bytes(b"stub")
            jobs = []
            for name in ("a.7z", "b.7z", "c.7z"):
                (root / "downloads" / name).write_bytes(b"x")
                jobs.append({"archivePath": str(root / "downloads" / name), "modName": name})
            queue_file = Path(mo2_archive_installer.write_mo2_archive_queue(root, "P", jobs))
            installed = mock.Mock()
            installed.name.return_value = "A"
            installed.comments.return_value = ""
            organizer = mock.Mock()
            organizer.pluginDataPath.return_value = str(root / "plugins" / "data")
            organizer.profilePath.return_value = str(root / "profiles" / "P")
            organizer.profileName.return_value = "P"

            def install(_path, _name):
                request_queue_cancellation(queue_file)  # the user cancels while MO2 blocks here
                return installed

            organizer.installMod.side_effect = install
            plugin = module.MVTBArchiveInstaller()
            self.assertTrue(plugin.init(organizer))
            organizer.onUserInterfaceInitialized.call_args.args[0](None)
            while scheduled:
                scheduled.pop(0)()
            result = json.loads(queue_file.read_text(encoding="utf-8"))
            self.assertEqual([job["status"] for job in result["jobs"]], ["completed", "cancelled", "cancelled"])
            self.assertTrue(result["finished"])
            organizer.installMod.assert_called_once()

            # The old request must not cancel the next queue.
            mo2_archive_installer.write_mo2_archive_queue(root, "P", jobs)
            self.assertFalse(cancel_request_path(queue_file).exists())


class QueueCancellationTests(unittest.TestCase):
    """The Toolkit must wait for the active install, whichever callback reports the cancel."""

    def make_queue(self, root: Path, manager: str) -> Path:
        archive = root / "a.7z"
        archive.write_bytes(b"x")
        jobs = [{"archivePath": str(archive)}, {"archivePath": str(archive)}]
        if manager == "mo2":
            instance = make_mo2_instance(root / "mo2", "P")
            (instance / "ModOrganizer.exe").write_bytes(b"stub")
            return Path(mo2_archive_installer.write_mo2_archive_queue(instance, "P", jobs))
        (root / "vortex").mkdir(exist_ok=True)
        return Path(vortex_archive_installer.write_vortex_archive_queue(root / "vortex", "skyrimse", jobs))

    def test_wait_continues_after_cancel_and_leaves_queue_json_to_the_plugin(self):
        def cancelled(*_args):
            raise OperationCancelled("cancelled")

        waiters = {"mo2": mo2_archive_installer.wait_for_mo2_archive_queue,
                   "vortex": vortex_archive_installer.wait_for_vortex_archive_queue}
        for manager, wait in waiters.items():
            for source in ("cancel_check", "progress_callback"):
                with self.subTest(manager=manager, source=source), tempfile.TemporaryDirectory() as temporary:
                    queue_file = self.make_queue(Path(temporary), manager)
                    before = queue_file.read_bytes()
                    polls = []

                    def plugin_step(_seconds):
                        polls.append(1)
                        self.assertTrue(cancel_request_path(queue_file).exists())
                        if len(polls) < 3:
                            self.assertEqual(queue_file.read_bytes(), before)
                            return
                        payload = json.loads(before)
                        payload["jobs"][0]["status"], payload["jobs"][1]["status"] = "completed", "cancelled"
                        payload["finished"] = True
                        queue_file.write_text(json.dumps(payload), encoding="utf-8")

                    with mock.patch("time.sleep", plugin_step), \
                            mock.patch.object(vortex_archive_installer, "_vortex_is_running", return_value=True):
                        result = wait(queue_file, **{source: cancelled})
                    self.assertEqual([job["status"] for job in result["jobs"]], ["completed", "cancelled"])
                    self.assertEqual(len(polls), 3)

    def test_rollback_waits_until_the_manager_is_closed(self):
        def cancelled(*_args):
            raise OperationCancelled("cancelled")

        for wait, manager in ((mo2_archive_installer.wait_for_mo2_to_close, "MO2"),
                              (vortex_archive_installer.wait_for_vortex_to_close, "Vortex")):
            with self.subTest(manager=manager), mock.patch("time.sleep"), \
                    mock.patch("mo2_vortex_bridge.vortex_direct.find_running_mod_managers",
                               side_effect=[[manager], [manager], []]) as running, \
                    self.assertLogs(LOGGER, logging.WARNING) as logs:
                wait(logger=LOGGER, progress_callback=cancelled)
            self.assertEqual(running.call_count, 3)
            self.assertEqual(len(logs.output), 1)

    def test_cancelled_queue_of_a_closed_manager_can_be_replaced(self):
        for manager in ("mo2", "vortex"):
            with self.subTest(manager=manager), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                queue_file = self.make_queue(root, manager)
                jobs = [{"archivePath": str(root / "a.7z")}]
                write = ((lambda: mo2_archive_installer.write_mo2_archive_queue(root / "mo2", "P", jobs))
                         if manager == "mo2" else
                         (lambda: vortex_archive_installer.write_vortex_archive_queue(root / "vortex", "skyrimse", jobs)))
                running = mock.patch(
                    "mo2_vortex_bridge.vortex_direct.find_running_mod_managers", return_value=["MO2", "Vortex"])
                with running:
                    with self.assertRaises(FileExistsError):
                        write()
                    request_queue_cancellation(queue_file)
                    write()
                self.assertFalse(cancel_request_path(queue_file).exists())

    def test_unfinished_queue_of_a_closed_manager_can_be_replaced(self):
        for manager in ("mo2", "vortex"):
            with self.subTest(manager=manager), tempfile.TemporaryDirectory() as temporary, \
                    mock.patch("mo2_vortex_bridge.vortex_direct.find_running_mod_managers", return_value=[]):
                root = Path(temporary)
                queue_file = self.make_queue(root, manager)
                jobs = [{"archivePath": str(root / "a.7z"), "modName": "New"}]
                if manager == "mo2":
                    mo2_archive_installer.write_mo2_archive_queue(root / "mo2", "P", jobs)
                else:
                    vortex_archive_installer.write_vortex_archive_queue(root / "vortex", "skyrimse", jobs)
                self.assertEqual([job["modName"] for job in json.loads(queue_file.read_text(encoding="utf-8"))["jobs"]], ["New"])

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed in this test environment")
    def test_vortex_extension_honours_cancellation(self):
        extension = PACKAGE / "data" / "vortex_plugin" / vortex_archive_installer.EXTENSION_ID / "index.js"
        harness = Path(__file__).with_name("vortex_archive_queue_cancel_harness.js")
        completed = subprocess.run([shutil.which("node"), str(harness), str(extension)],
                                   capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)


class CollectionJsonRoundTripTests(unittest.TestCase):
    def test_mo2_collection_json_is_anonymous_and_importable(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = make_mo2_instance(root / "source", "Real Profile Name")
            target = make_mo2_instance(root / "target", "Dst")
            output = root / "collection.json"
            collection_transfer.export_mo2_profile_as_collection_bundle(
                source, "Real Profile Name", "skyrimse", output, LOGGER)
            original = read_mo2_priority_snapshot(
                (source / "profiles" / "Real Profile Name" / "mvtb" / "mo2-priority.json").read_bytes())

            manifest, members = read_bundle_contents(output)
            snapshot = read_mo2_priority_snapshot(members[MO2_PRIORITY_MEMBER])
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot["sourceProfile"], "Anonymous Profile")
            self.assertEqual(snapshot["entries"], original["entries"])
            self.assertNotEqual(snapshot["snapshotId"], original["snapshotId"])
            self.assertNotIn(original["snapshotId"], json.dumps(manifest))
            profile = manifest["profiles"][0]
            self.assertEqual(profile_data_metadata(profile)["mo2PrioritySnapshotId"], snapshot["snapshotId"])

            # Shared by the MO2 and the Vortex import path.
            validated = validate_profile_payload_members(
                profile, members, manifest["extensions"]["transferSelection"])
            self.assertEqual(len(validated["mo2_priority"]), 1)

            user_data = root / "vortex"
            vortex_profile = user_data / "skyrimse" / "profiles" / "p1"
            vortex_profile.mkdir(parents=True)
            stats = write_profile_payload_to_vortex(
                user_data, "skyrimse", "Skyrim Special Edition", "p1", vortex_profile, profile, members,
                {**manifest["extensions"]["transferSelection"], "save_games": False, "game_settings": False}, LOGGER)
            self.assertEqual(stats["mo2PrioritySnapshotWritten"], 1)

            with self.assertLogs(LOGGER, logging.INFO) as logs:
                transfer.import_bundle_to_mo2_profile(output, target, "Imported", LOGGER)
            self.assertTrue(any("Validated preserved MO2 profile priority snapshot" in line for line in logs.output))
            modlist = (target / "profiles" / "Imported" / "modlist.txt").read_text(encoding="utf-8-sig")
            self.assertEqual([line[1:] for line in modlist.splitlines() if line.startswith("+")], list(MODS))


class SmallerCrashTests(unittest.TestCase):
    def handoff_text(self, root: Path, game: str) -> str:
        source = make_mo2_instance(root / "source", "Src")
        (root / "vortex").mkdir()
        bundle = root / "profile.mvtb"
        transfer.export_mo2_bundle(source, "Src", "skyrimse", bundle, LOGGER)
        if game != "skyrimse":
            manifest, members = read_bundle_contents(bundle)
            manifest["game"]["domain"] = game
            bundle.unlink()
            transfer.create_bundle(bundle, manifest, extra_files=members, logger=LOGGER)
        transfer.prepare_vortex_handoff(bundle, root / "vortex", root / "out", None, LOGGER)
        return next(root.rglob("IMPORT_INSTRUCTIONS.txt")).read_text(encoding="utf-8")

    def test_vortex_handoff_is_written_with_the_matching_plugin_order_note(self):
        for game, expected in (("skyrimse", "Plugin activation/order follows"),
                               ("morrowind", "Morrowind plugin activation/order is not applied")):
            with self.subTest(game=game), tempfile.TemporaryDirectory() as temporary:
                self.assertIn(expected, self.handoff_text(Path(temporary), game))

    def test_default_bundle_output_path_contains_a_timestamp(self):
        with tempfile.TemporaryDirectory() as temporary:
            self.assertRegex(str(gui._default_output_path(Path(temporary))), r"\d{4}")

    def test_morrowind_timestamps_without_follow_symlinks_support(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            profile = root / "profiles" / "P"
            profile.mkdir(parents=True)
            (profile / "modlist.txt").write_text("+Mod\n", encoding="utf-8")
            (root / "mods" / "Mod").mkdir(parents=True)
            for name in ("A.esm", "B.esp"):
                (root / "mods" / "Mod" / name).write_bytes(b"x")
            with mock.patch.object(os, "supports_follow_symlinks", set()):
                result = plugin_order_adapters.apply_mo2_morrowind_filetime_order(
                    root / "mods", profile, ["A.esm", "B.esp"])
            self.assertTrue(result["fileTimeOrderVerified"], result)


if __name__ == "__main__":
    unittest.main()
