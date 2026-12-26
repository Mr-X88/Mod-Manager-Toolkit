# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import os
import queue
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mo2_vortex_bridge.collection_gui import (
    CollectionTransferPanel,
    _collection_default_vortex_user_data_root,
    _collection_infer_vortex_instance_number,
    _collection_vortex_instance_user_data_path,
)


class CollectionVortexInstanceSelectorTests(unittest.TestCase):
    def test_instance_is_inferred_and_sibling_path_is_preserved(self):
        with tempfile.TemporaryDirectory() as temporary:
            data_root = Path(temporary) / "Vortex Data"
            instance2 = data_root / "Instance2"
            instance2.mkdir(parents=True)
            self.assertEqual(_collection_infer_vortex_instance_number(instance2), 2)
            # Without this patch, a Vortex that is installed on this PC is used.
            with patch(
                "mo2_vortex_bridge.collection_gui.discover_vortex_executable",
                side_effect=FileNotFoundError,
            ):
                self.assertEqual(
                    _collection_vortex_instance_user_data_path(3, instance2),
                    (data_root / "Instance3").resolve(),
                )
                self.assertEqual(
                    _collection_vortex_instance_user_data_path(10, data_root),
                    (data_root / "Instance10").resolve(),
                )

    def test_windows_instance_paths_are_inferred_even_on_non_windows_hosts(self):
        self.assertEqual(
            _collection_infer_vortex_instance_number(r"C:\MockVortex\Vortex Data\Instance2"), 2,
        )
        self.assertEqual(
            _collection_infer_vortex_instance_number(r"C:\MockVortex\Vortex Data\Instance10\state.v2"), 10,
        )

    def test_instance_one_uses_roaming_vortex_root(self):
        with tempfile.TemporaryDirectory() as temporary:
            appdata = Path(temporary) / "AppData" / "Roaming"
            with patch.dict(os.environ, {"APPDATA": str(appdata)}):
                expected = (appdata / "Vortex").resolve()
                self.assertEqual(_collection_default_vortex_user_data_root(), expected)
                self.assertEqual(_collection_vortex_instance_user_data_path(1), expected)
                self.assertEqual(_collection_infer_vortex_instance_number(expected), 1)

    def test_instance_two_uses_profile_transfer_executable_location_not_roaming_sibling(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "VortexInstall"
            executable = root / "app" / "Vortex.exe"
            executable.parent.mkdir(parents=True)
            executable.touch()
            roaming_anchor = Path(temporary) / "AppData" / "Roaming" / "Vortex"
            with patch(
                "mo2_vortex_bridge.collection_gui.discover_vortex_executable",
                return_value=executable,
            ):
                selected = _collection_vortex_instance_user_data_path(2, roaming_anchor)
            self.assertEqual(selected, root / "Vortex Data" / "Instance2")
            # The Windows temp folder is itself inside AppData, so compare only the rest.
            self.assertFalse(selected.is_relative_to(Path(temporary) / "AppData"))


class CollectionGuiQueueResponsivenessTests(unittest.TestCase):
    def test_drain_processes_no_more_than_100_logs_per_tk_slice(self):
        messages = queue.Queue()
        for index in range(150):
            messages.put(("log", f"line {index}", 20))
        appended = []
        scheduled = []
        holder = type("Holder", (), {})()
        holder.messages = messages
        holder._append_logs = lambda entries: appended.extend(entries)
        holder._drain = lambda: CollectionTransferPanel._drain(holder)
        holder.after = lambda delay, callback: scheduled.append((delay, callback))

        CollectionTransferPanel._drain(holder)

        first_count = len(appended)
        self.assertGreater(first_count, 0)
        self.assertLessEqual(first_count, 60)
        self.assertEqual(messages.qsize(), 150 - first_count)
        self.assertEqual(scheduled[-1][0], 10)

        CollectionTransferPanel._drain(holder)
        self.assertEqual(len(appended), 120)
        CollectionTransferPanel._drain(holder)
        self.assertEqual(len(appended), 150)
        self.assertEqual([entry[0] for entry in appended], [f"line {index}" for index in range(150)])
        self.assertEqual(messages.qsize(), 0)
        self.assertEqual(scheduled[-1][0], 120)

    def test_workflow_notebook_height_tracks_the_active_collection_page(self):
        class FakePage:
            def __init__(self, path, requested_height):
                self.path = path
                self.requested_height = requested_height
                self.idle_updates = 0

            def __str__(self):
                return self.path

            def update_idletasks(self):
                self.idle_updates += 1

            def winfo_reqheight(self):
                return self.requested_height

        class FakeNotebook:
            def __init__(self, selected):
                self.selected = selected
                self.configured_heights = []
                self.idle_updates = 0

            def select(self):
                return self.selected

            def configure(self, **kwargs):
                self.configured_heights.append(kwargs["height"])

            def update_idletasks(self):
                self.idle_updates += 1

        panel = object.__new__(CollectionTransferPanel)
        panel.export_page = FakePage(".export", 214)
        panel.import_page = FakePage(".import", 612)
        panel.workflow = FakeNotebook(".export")
        panel.content_canvas = Mock()
        panel.content_canvas.bbox.return_value = (0, 0, 900, 700)

        CollectionTransferPanel._fit_workflow_to_selected_page(panel)
        self.assertEqual(panel.workflow.configured_heights, [214])
        panel.content_canvas.configure.assert_called_once_with(scrollregion=(0, 0, 900, 700))

        panel.workflow.selected = ".import"
        CollectionTransferPanel._fit_workflow_to_selected_page(panel)
        self.assertEqual(panel.workflow.configured_heights, [214, 612])

    def test_collection_workflow_notebook_does_not_expand_vertically(self):
        import inspect
        source = inspect.getsource(CollectionTransferPanel._build)
        self.assertIn('self.workflow.pack(fill="x")', source)
        self.assertNotIn('self.workflow.pack(fill="both", expand=True)', source)

    def test_progress_reaching_total_is_held_below_100_until_completion_event(self):
        messages = queue.Queue()
        holder = type("Holder", (), {})()
        holder.messages = messages
        holder._progress_tracking_state = {
            "operation": "collection-import", "phase_index": 0,
            "last_percent": 0, "last_emit_time": 0.0,
        }
        CollectionTransferPanel._queue_progress_message(holder, 6, 6, "Import phase done", "phase")
        self.assertEqual(
            messages.get_nowait(),
            ("progress", 99, 100, "Import phase done", "1/1 phases: 6/6"),
        )

    def test_obsolete_collection_export_note_is_removed_from_source_and_languages(self):
        project_root = Path(__file__).resolve().parents[1]
        gui_source = (project_root / "src" / "mo2_vortex_bridge" / "collection_gui.py").read_text(encoding="utf-8")
        self.assertNotIn("collection_export_note", gui_source)
        for language_file in (project_root / "languages").glob("*.json"):
            import json
            data = json.loads(language_file.read_text(encoding="utf-8"))
            translations = data.get("translations", {})
            self.assertNotIn("collection_export_note", translations, language_file.name)

    def test_long_log_line_is_shortened_only_for_tk_preview(self):
        from mo2_vortex_bridge.logging_setup import gui_log_preview
        huge = "BEGIN" + ("x" * 50_000) + "END"
        preview = gui_log_preview(huge, max_characters=2048)
        self.assertLessEqual(len(preview), 2048)
        self.assertTrue(preview.startswith("BEGIN"))
        self.assertTrue(preview.endswith("END"))
        self.assertIn("complete entry remains in the run log", preview)

    def test_both_large_workflows_bound_tk_log_queue_and_yield_frequently(self):
        import inspect
        collection_drain = inspect.getsource(CollectionTransferPanel._drain)
        from mo2_vortex_bridge.transfer_gui import ProfileTransferDialog
        transfer_drain = inspect.getsource(ProfileTransferDialog._drain)
        for source in (collection_drain, transfer_drain):
            self.assertIn("gui_log_preview(", source)
            self.assertIn("max_log_characters = 12 * 1024", source)
            self.assertIn("time_budget = 0.006", source)

    def test_export_button_callback_defers_filesystem_validation_to_worker(self):
        import inspect
        callback = inspect.getsource(CollectionTransferPanel._start_export_worker)
        worker = inspect.getsource(CollectionTransferPanel._export_bundle_worker)
        self.assertNotIn(".exists()", callback)
        self.assertNotIn("resolve_mo2_instance(", callback)
        self.assertIn("bundle.exists()", worker)
        self.assertIn("resolve_mo2_instance(mo2_instance)", worker)
        self.assertIn("Total Profile Data JSON export worker time", worker)

    def test_collection_import_backup_never_includes_installed_mod_files(self):
        import inspect
        from mo2_vortex_bridge.gui import VortexTransferApp

        collection_source = inspect.getsource(CollectionTransferPanel._import_bundle_worker_impl)
        backup_ui_source = inspect.getsource(VortexTransferApp._build_backup_tab)
        backup_start_source = inspect.getsource(VortexTransferApp._start_manager_backup)

        self.assertIn('def create_destination_backup(manager: str, root: str | Path)', collection_source)
        self.assertIn('backup_selection["mod_files"] = False', collection_source)
        self.assertIn('include_mod_files=False, include_downloads=False, selection=backup_selection', collection_source)
        self.assertNotIn('include_mod_files=include_mod_files)', collection_source)
        self.assertNotIn('include_mod_files=include_mod_files_for_backup', collection_source)

        # Collection sidecar payload selection remains independent from the
        # destination backup and continues to control the import itself.
        self.assertIn('extract_collection_mod_files_archive(', collection_source)
        self.assertIn('include_mod_files=include_mod_files,', collection_source)

        # The full installed-mod/staging/download backup option remains in
        # Backup / Restore and is confirmed there before the backup is run.
        self.assertIn('backup_include_mod_files', backup_ui_source)
        self.assertIn('include_mod_files = bool(selection.get("mod_files", False))', backup_start_source)
        self.assertIn('backup_full_confirm_message', backup_start_source)

    def test_native_collection_overwrite_preflight_runs_after_manager_close_and_before_backup(self):
        import inspect
        worker = inspect.getsource(CollectionTransferPanel._worker)
        import_worker = inspect.getsource(CollectionTransferPanel._import_bundle_worker)
        impl = inspect.getsource(CollectionTransferPanel._import_bundle_worker_impl)
        drain = inspect.getsource(CollectionTransferPanel._drain)
        self.assertLess(worker.rindex("close_running_mod_managers("), worker.rindex("result = worker(context, *args)"))
        ordered_markers = [
            "clear_stale_vortex_leveldb_lock",
            "load_vortex_leveldb_state",
            "find_vortex_collection_by_name",
            "overwrite_existing = bool(confirm(",
            "_import_bundle_worker_impl(context",
        ]
        positions = [import_worker.index(marker) for marker in ordered_markers]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('"collection_exists_overwrite_prompt"', import_worker)
        self.assertIn("raise OperationCancelled", import_worker)
        self.assertLess(impl.index("inspect_bundle(bundle"), impl.index('backup_path = create_destination_backup("Vortex", user_data'))
        self.assertLess(drain.index("self._show_centered_confirmation("), drain.index('elif kind == "progress"'))

    def _run_native_collection_import_preflight(self, *, existing=True, confirm=True):
        from mo2_vortex_bridge import collection_gui
        from mo2_vortex_bridge.worker_runtime import OperationCancelled

        panel = object.__new__(CollectionTransferPanel)
        panel._t = lambda key: {
            "collection_exists_overwrite_prompt": "Overwrite {name} for {game}?",
            "transfer_confirm_title": "Confirm",
        }.get(key, key)
        context = SimpleNamespace(
            logger=Mock(), check_cancelled=Mock(),
            confirm=Mock(return_value=confirm),
        )
        args = (
            "C:/Vortex Data/Instance2", "skyrimse", "profile-1", "9 SE 1.7.104",
            "C:/Vortex Downloads", None, False, [["name", "version"]],
            True, {"profile_membership": True}, False,
        )
        state = {"persistent": {"mods": {"skyrimse": {}}}}
        match = ("vortex_collection_old", {"attributes": {"name": "9 SE 1.7.104"}}) if existing else None
        impl_result = {"ok": True}
        with (
            patch.object(collection_gui, "clear_stale_vortex_leveldb_lock") as clear_lock,
            patch.object(collection_gui, "load_vortex_leveldb_state", return_value=state) as load_state,
            patch.object(collection_gui, "_resolve_vortex_game_id", return_value="skyrimse"),
            patch.object(collection_gui, "find_vortex_collection_by_name", return_value=match),
            patch.object(panel, "_import_bundle_worker_impl", return_value=impl_result) as impl,
        ):
            if existing and not confirm:
                with self.assertRaises(OperationCancelled):
                    CollectionTransferPanel._import_bundle_worker(
                        panel, context, "bundle.mvtb", "vortex_collection", *args,
                    )
                impl.assert_not_called()
            else:
                result = CollectionTransferPanel._import_bundle_worker(
                    panel, context, "bundle.mvtb", "vortex_collection", *args,
                )
                self.assertEqual(result, impl_result)
                self.assertEqual(impl.call_args.args[-1], bool(existing and confirm))
            clear_lock.assert_called_once()
            load_state.assert_called_once()
        if existing:
            context.confirm.assert_called_once_with("Confirm", "Overwrite 9 SE 1.7.104 for skyrimse?")
        else:
            context.confirm.assert_not_called()

    def test_native_collection_overwrite_cancel_stops_before_import_worker(self):
        self._run_native_collection_import_preflight(existing=True, confirm=False)

    def test_native_collection_overwrite_yes_passes_explicit_replace_flag(self):
        self._run_native_collection_import_preflight(existing=True, confirm=True)

    def test_native_collection_import_without_duplicate_skips_confirmation(self):
        self._run_native_collection_import_preflight(existing=False, confirm=False)

    def test_manager_preflight_prompt_does_not_capture_mousewheel_or_grab_window(self):
        import inspect
        from mo2_vortex_bridge.manager_dialogs import _show_centered_yes_cancel_async
        source = inspect.getsource(_show_centered_yes_cancel_async)
        self.assertNotIn("dialog.grab_set(", source)
        self.assertNotIn("dialog.wait_window(", source)
        self.assertIn("on_decision", source)

    def test_collection_export_runs_on_lower_priority_background_worker(self):
        import inspect
        worker = inspect.getsource(CollectionTransferPanel._worker)
        self.assertIn("lower_current_thread_priority()", worker)


    def test_profile_management_enablement_is_covered_by_pre_mutation_rollback_snapshot(self):
        import inspect
        source = inspect.getsource(CollectionTransferPanel._import_bundle_worker_impl)
        self.assertIn('user_data = str(args[0])', source)
        self.assertLess(
            source.index('backup_path = create_destination_backup('),
            source.index('enable_vortex_profile_management(user_data, context.logger)'),
        )
        self.assertIn('str(context.rollback_backup_path) if getattr(context, "rollback_backup_path", None)', source)

    def test_vortex_collection_import_allows_verified_mod_file_sidecar(self):
        import inspect
        source = inspect.getsource(CollectionTransferPanel._sync_import_mod_files_option)
        worker_source = inspect.getsource(CollectionTransferPanel._import_bundle_worker_impl)
        self.assertNotIn("import_target_var", source)  # the option does not depend on the target
        self.assertIn('extract_collection_mod_files_archive(', worker_source)
        self.assertIn('import_collection_mod_files_to_vortex(', worker_source)
        self.assertIn('dir=vortex_temp_parent', worker_source)
        self.assertIn('temporary extraction root', worker_source)
        self.assertIn('pre_resolved_mod_ids=mod_transfer_result.get("modIdBySourceRef", {})', worker_source)
        self.assertIn('mod_files_root=None, mod_files_index=None', worker_source)
        self.assertLess(
            worker_source.index('create_vortex_collection_from_bundle('),
            worker_source.index('import_collection_mod_files_to_vortex('),
        )
        native_start = worker_source.index('        if archive_file_installer:\n')
        native_end = worker_source.index('return {"destination": "Vortex Collection", **collection_result}', native_start)
        native_branch = worker_source[native_start:native_end]
        self.assertLess(
            native_branch.index('import_collection_mod_files_to_vortex('),
            native_branch.index('launch_vortex_archive_queue('),
        )
        self.assertIn('selection=native_collection_profile_selection', native_branch)
        self.assertIn('profile_plan = import_bundle_to_vortex_profile(', native_branch)
        self.assertIn('rollback_collection_mod_files_from_vortex', worker_source)

        # The legacy native-Collection path (Archive file Installer disabled)
        # must follow the same profile-scoped rule policy. No sidecar or native
        # Collection import may send MMT-owned relationships to global rules.
        legacy_start = worker_source.index(
            '        backup_path = create_destination_backup("Vortex", user_data)',
            native_end,
        )
        legacy_branch = worker_source[legacy_start:]
        self.assertIn('selection=native_collection_profile_selection', legacy_branch)
        self.assertGreaterEqual(legacy_branch.count('profile_scoped_rule_storage=True'), 2)
        self.assertIn(
            'native_collection_profile_selection = _native_collection_profile_transfer_selection(selection)',
            worker_source,
        )


    def test_mo2_collection_sidecar_is_extracted_before_profile_transfer_import(self):
        import inspect
        worker_source = inspect.getsource(CollectionTransferPanel._import_bundle_worker_impl)
        mo2_start = worker_source.index('        if target == "mo2":\n')
        mo2_end = worker_source.index('        if target == "vortex_profile":\n', mo2_start)
        mo2_branch = worker_source[mo2_start:mo2_end]
        self.assertLess(
            mo2_branch.index('extract_collection_mod_files_archive('),
            mo2_branch.index('import_bundle_to_mo2_profile('),
        )
        self.assertIn('source_mods_root=source_mods_root', mo2_branch)
        self.assertIn('include_mod_files=include_mod_files', mo2_branch)


    def test_mousewheel_over_collection_logs_scrolls_only_the_log_widget(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        class FakeWidget:
            def __init__(self, master=None):
                self.master = master

        log_frame = FakeWidget()
        log_text_child = FakeWidget(log_frame)
        panel = object.__new__(CollectionTransferPanel)
        panel.app = SimpleNamespace(
            main_notebook=SimpleNamespace(select=lambda: "collection-page"),
            collection_page="collection-page",
        )
        panel.log_frame = log_frame
        panel.log_text = Mock()
        panel.content_canvas = Mock()
        event = SimpleNamespace(widget=log_text_child, delta=-120, num=None)

        handled = CollectionTransferPanel._on_content_mousewheel(panel, event)

        self.assertEqual(handled, "break")
        panel.log_text.yview_scroll.assert_called_once_with(1, "units")
        panel.content_canvas.yview_scroll.assert_not_called()

    def test_mousewheel_outside_collection_logs_scrolls_the_outer_page(self):
        from types import SimpleNamespace
        from unittest.mock import Mock

        panel = object.__new__(CollectionTransferPanel)
        panel.app = SimpleNamespace(
            main_notebook=SimpleNamespace(select=lambda: "collection-page"),
            collection_page="collection-page",
        )
        panel.log_frame = object()
        panel.log_text = Mock()
        panel.content_canvas = Mock()
        event = SimpleNamespace(widget=object(), delta=120, num=None)

        handled = CollectionTransferPanel._on_content_mousewheel(panel, event)

        self.assertEqual(handled, "break")
        panel.content_canvas.yview_scroll.assert_called_once_with(-1, "units")
        panel.log_text.yview_scroll.assert_not_called()

    def test_collection_data_selection_matches_profile_transfer_vertical_groups(self):
        import inspect
        export_source = inspect.getsource(CollectionTransferPanel._build_selection_group)
        import_source = inspect.getsource(CollectionTransferPanel._build_import_selection_group)
        self.assertIn("SELECTION_UI_GROUPS", export_source)
        self.assertIn("SELECTION_UI_GROUPS", import_source)
        self.assertIn("holder.pack(fill=\"x\", anchor=\"w\", pady=1)", export_source)
        self.assertIn("holder.pack(fill=\"x\", anchor=\"w\", pady=1)", import_source)
        self.assertIn("mod_files_group", export_source)
        self.assertIn("mod_files_group", import_source)

    def test_run_worker_hands_approved_manager_close_to_background_thread(self):
        panel = object.__new__(CollectionTransferPanel)
        panel.worker_running = False
        panel.app = SimpleNamespace(_operation_in_progress=lambda: False)
        panel.run_button = Mock()
        panel.cancel_button = Mock()
        panel.progress = Mock()
        panel.status_var = SimpleNamespace(set=Mock())
        panel._t = lambda key: key
        panel._set_collection_matching_controls_state = Mock()

        with patch("mo2_vortex_bridge.collection_gui.threading.Thread") as thread:
            panel._run_worker(
                "collection-export", lambda _context: {}, "argument", manager_names_to_close=["MO2"],
            )

        self.assertEqual(thread.call_args.kwargs["args"], (
            "collection-export", thread.call_args.kwargs["args"][1], ("argument",), ("MO2",),
        ))
        self.assertTrue(panel.worker_running)
        thread.return_value.start.assert_called_once_with()

    def test_worker_closes_approved_manager_before_running_export(self):
        panel = object.__new__(CollectionTransferPanel)
        panel.messages = queue.Queue()
        panel._cancel_event = __import__("threading").Event()
        panel.app = SimpleNamespace(
            project_root=Path("/tmp/mvtb-test"),
            _take_deferred_scan_logs=lambda: [],
        )
        panel._queue_progress_message = lambda *message: panel.messages.put(("progress", *message))
        order = []
        logger = logging.getLogger("mvtb.test.collection.worker.close-order")
        logger.handlers.clear()
        context = SimpleNamespace(logger=logger, run_dir=Path("/tmp/mvtb-test-run"))

        def export_worker(_context):
            order.append("export")
            return {"output": "ok"}

        def close_managers(**kwargs):
            order.append("close")
            self.assertEqual(kwargs["manager_names"], ("MO2",))
            return []

        try:
            with patch("mo2_vortex_bridge.collection_gui.start_run", return_value=context), \
                 patch("mo2_vortex_bridge.collection_gui.finish_run"), \
                 patch("mo2_vortex_bridge.collection_gui.close_running_mod_managers", side_effect=close_managers):
                panel._worker("collection-export", export_worker, (), ("MO2",))
            self.assertEqual(order, ["close", "export"])
            queued = []
            while not panel.messages.empty():
                queued.append(panel.messages.get_nowait())
            self.assertIn("progress", [message[0] for message in queued])
            self.assertEqual(queued[-1][0], "done")
        finally:
            logger.handlers.clear()


if __name__ == "__main__":
    unittest.main()
