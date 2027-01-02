# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""The real main window: what it shows, in which order, and what its controls do.

The window is built once, hidden and without the managers of this computer. Its
English texts are the translation keys, so the tests do not depend on wording.
"""
from __future__ import annotations

import json
import logging
import queue
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from types import SimpleNamespace

import pytest

from mo2_vortex_bridge import collection_gui, gui, localization, skyrim_version_gui, transfer_gui
from mo2_vortex_bridge.manager_dialogs import _show_centered_yes_cancel_async
from mo2_vortex_bridge.progress_style import ProgressDisplay
from mo2_vortex_bridge.selection import SELECTION_UI_GROUPS

LANGUAGES = Path(__file__).resolve().parents[1] / "languages"
GREY = "#555555"
MOD_FILE_OPTIONS = [
    "check_auto_root_injector", "local_mod_files_legal_notice", "check_vortex_fomod_to_mo2_plus",
    "desc_vortex_fomod_to_mo2_plus", "check_reconstruct_fomod", "desc_reconstruct_fomod",
    "check_archive_file_installer", "check_fomod_archive_file_installer_mode", "archive_file_installer_description",
]
# Names of programs and versions are the same in every language.
SAME_IN_EVERY_LANGUAGE = {"Wabbajack"}


def _text(widget) -> str:
    try:
        text = str(widget.cget("text"))
    except tk.TclError:
        return ""
    return "" if text.startswith("PY_VAR") else text


def _children(widget) -> list:
    """The shown children from top to bottom."""
    if isinstance(widget, ttk.Notebook):
        return [widget.nametowidget(name) for name in widget.tabs()]
    if isinstance(widget, tk.Canvas):
        return [widget.nametowidget(widget.itemcget(item, "window"))
                for item in widget.find_all() if widget.type(item) == "window"]
    cells = sorted(widget.grid_slaves(), key=lambda child: (int(child.grid_info()["row"]), int(child.grid_info()["column"])))
    return list(widget.pack_slaves()) + cells


def _shown(widget) -> list:
    found = []
    for child in _children(widget):
        found += [child, *_shown(child)]
    return found


def _texts(widget) -> list[str]:
    return [text for text in map(_text, _shown(widget)) if text]


def _named(widget, text: str):
    return next(child for child in _shown(widget) if _text(child) == text)


def _all(widget):
    yield widget
    for child in widget.winfo_children():
        yield from _all(child)


def _left(widget) -> int:
    """The indentation of a packed widget in pixels."""
    padding = widget.pack_info()["padx"]
    return int(padding[0] if isinstance(padding, tuple) else padding)


def _has_its_own_row(widget) -> bool:
    if widget.winfo_manager() == "pack":
        return widget.pack_info()["side"] == "top"
    return widget.master.grid_slaves(row=widget.grid_info()["row"]) == [widget]


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    folder = tmp_path_factory.mktemp("window")
    keys = json.loads((LANGUAGES / "en.json").read_text("utf-8"))["translations"]
    languages = {"en": {"name": "English", "translations": {key: key for key in keys}},
                 "de": {"name": "Deutsch", "translations": {key: f"DE {key}" for key in keys}}}
    catalogs, language = dict(localization._CATALOGS), localization._LANGUAGE
    detections: list[str] = []
    with pytest.MonkeyPatch.context() as patch:
        for name in ("APPDATA", "LOCALAPPDATA", "USERPROFILE"):
            patch.setenv(name, str(folder / name))
        patch.setattr(gui, "_project_root", lambda: folder)
        patch.setattr(gui, "_load_language_files", lambda _folder: languages)
        patch.setattr(gui, "detect_mo2_instance", lambda: None)
        patch.setattr(transfer_gui, "detect_mo2_instance", lambda: None)
        patch.setattr(collection_gui, "_find_existing_mo2_instance", lambda: None, raising=False)
        patch.setattr(gui.VortexTransferApp, "_start_cleanup_gamefolder_detection",
                      lambda _self: detections.append("started"))
        try:
            window = gui.VortexTransferApp()
        except tk.TclError as exc:
            pytest.skip(f"no display: {exc}")
        window.withdraw()
        window.detections = detections
        window.built_at = time.monotonic()
        yield window
        for name in window.tk.splitlist(window.tk.call("after", "info")):
            window.tk.call("after", "cancel", name)
        window.destroy()
    localization.configure_localization({code: {"translations": texts} for code, texts in catalogs.items()}, language)


@pytest.fixture
def shown_messages(monkeypatch):
    """Record every message box instead of opening it."""
    shown: list[tuple[str, str]] = []
    for name in ("showinfo", "showwarning", "showerror", "askyesno"):
        def box(_title, text, _name=name, **_options):
            shown.append((_name, text))
            return True
        monkeypatch.setattr(f"tkinter.messagebox.{name}", box)
    return shown


@pytest.fixture
def chosen(monkeypatch):
    """Answer every file dialog with ``chosen.file`` and keep its options."""
    answer = SimpleNamespace(file="", options={})

    def dialog(**options):
        answer.options = options
        return answer.file
    monkeypatch.setattr("tkinter.filedialog.askopenfilename", dialog)
    return answer


def _patterns(chosen) -> list[str]:
    return [pattern for _label, pattern in chosen.options["filetypes"]]


# --- whole window -------------------------------------------------------------------------------

def test_the_tabs_and_their_order(app):
    tabs = [app.main_notebook.tab(name, "text") for name in app.main_notebook.tabs()]
    assert tabs == ["tab_information", "tab_profile_transfer", "tab_collection_transfer", "tab_backup_restore",
                    "tab_skyrim_versions", "tab_cleanup"]
    workflow = app.collection_panel.workflow
    assert [workflow.tab(name, "text") for name in workflow.tabs()] == [
        "collection_export_tab", "collection_create_tab", "Wabbajack"]


def test_every_text_follows_a_change_of_the_language(app):
    def texts():
        return {widget: _text(widget) for widget in _all(app) if _text(widget)}

    before = texts()
    app.language_var.set("Deutsch")
    app._on_language_changed()
    try:
        after = texts()
        tabs = [book.tab(name, "text") for book in (app.main_notebook, app.collection_panel.workflow) for name in book.tabs()]
        headings = [tree.heading(column, "text") for tree in _all(app) if isinstance(tree, ttk.Treeview)
                    for column in tree["columns"]]
    finally:
        app.language_var.set("English")
        app._on_language_changed()
    assert len(after) > 400
    unchanged = [text for widget, text in after.items()
                 if before.get(widget) == text and any(letter.isalpha() for letter in text)]
    # The version, product names and links to other programs keep their text.
    assert {text for text in unchanged if "_" in text} == set()
    assert {text for text in [*tabs, *headings] if text and not text.startswith("DE ")} <= SAME_IN_EVERY_LANGUAGE
    assert not [text for text in texts().values() if text.startswith("DE ")]


# --- Overview -----------------------------------------------------------------------------------

def test_overview_links_open_their_pages(app, monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(gui.webbrowser, "open_new_tab", opened.append)
    links = {**dict(gui.INFO_FEATURE_LINKS), **dict(gui.INFO_RECOMMENDED_LINKS)}
    assert links == {
        "info_feature_link_nexus": "https://www.nexusmods.com/skyrimspecialedition/mods/203264?tab=description",
        "info_feature_link_github": "https://github.com/Mr-X88/Mod-Manager-Toolkit",
        "info_recommended_root_builder": "https://www.nexusmods.com/skyrimspecialedition/mods/31720?tab=files",
        "info_recommended_fomod_plus": "https://www.nexusmods.com/site/mods/2088?tab=files",
    }
    for key, url in links.items():
        _named(app.info_page, key).event_generate("<Button-1>")
        assert opened.pop() == url and opened == []


def test_overview_filter_shows_only_matching_games(app):
    tree = app.info_games_tree
    assert tree["columns"] == ("game", "dlc", "store", "manager")
    everything = len(tree.get_children(""))
    assert everything == len(gui.INFO_GAME_COVERAGE)
    app.info_game_filter_var.set("skyrim")
    rows = [" ".join(map(str, tree.item(row, "values"))).casefold() for row in tree.get_children("")]
    app.info_game_filter_var.set("")
    assert 0 < len(rows) < everything and all("skyrim" in row for row in rows)
    assert len(tree.get_children("")) == everything


@pytest.mark.parametrize("over_list", [True, False])
def test_overview_wheel_scrolls_the_list_or_the_page(app, monkeypatch, over_list):
    scrolled: list[tuple] = []
    app.main_notebook.select(app.info_page)
    for name in ("info_games_tree", "info_canvas"):
        monkeypatch.setattr(getattr(app, name), "yview_scroll", lambda *args, _name=name: scrolled.append((_name, *args)))
    below = app.info_games_scrollbars[0] if over_list else app.info_content
    monkeypatch.setattr(app, "winfo_containing", lambda *_args: below)
    assert app._on_info_mousewheel(SimpleNamespace(x_root=0, y_root=0, num=0, delta=-240)) == "break"
    assert scrolled == [("info_games_tree" if over_list else "info_canvas", 2, "units")]


def test_overview_texts_are_wrapped_to_the_width_of_the_window(app):
    app._on_info_canvas_resize(SimpleNamespace(width=700))
    assert {int(str(app._info_labels[key].cget("wraplength"))) for key in ("intro", "features", "dlc", "scope")} == {658}


# --- Profile Transfer and Collections: selection ------------------------------------------------

def _selection_pages(app):
    panel = app.collection_panel
    return {
        "transfer": (app.transfer_panel, app.transfer_panel.transfer_selection_checkboxes),
        "export": (panel.export_page, panel.selection_checkboxes),
        "import": (panel.import_options, panel.import_selection_checkboxes),
    }


@pytest.mark.parametrize("page", ["transfer", "export", "import"])
def test_selection_lists_every_option_below_each_other_in_two_groups(app, page):
    container, checks = _selection_pages(app)[page]
    groups = {"metadata": "metadata_group", "profile_rules": "profile_rules_group"}
    for group_key, keys in SELECTION_UI_GROUPS:
        frame = _named(container, groups[group_key])
        assert [text for text in _texts(frame) if text in {f"check_{key}" for key in keys}] == [f"check_{key}" for key in keys]
        for key in keys:
            # Each option has its own row, so nothing stands next to it.
            check = _named(frame, f"check_{key}")
            row = check.master
            assert _has_its_own_row(check) and (row is frame or row.master is frame and _has_its_own_row(row))
            assert str(check.cget("variable")) == str(checks[key].cget("variable"))
    assert "mod_files_group" in _texts(container)


@pytest.mark.parametrize("page", ["transfer", "export"])
def test_file_size_stands_between_archive_and_hash(app, page):
    container, _checks = _selection_pages(app)[page]
    texts = _texts(container)
    start = texts.index("check_archive")
    assert texts[start:start + 3] == [
        "check_archive", "check_calculate_archive_file_size", "check_calculate_archive_file_hash"]


@pytest.mark.parametrize("page", ["transfer", "import"])
def test_mod_file_options_have_the_same_order_and_indentation(app, page):
    container, _checks = _selection_pages(app)[page]
    group = _named(container, "mod_files_group")
    texts = _texts(group)
    assert texts[0] == "check_mod_files"
    assert [text for text in texts if text != "check_fomod_archive_verification"][1:] == MOD_FILE_OPTIONS
    if page == "transfer":
        assert texts[texts.index("check_fomod_archive_verification") + 1] == "check_vortex_fomod_to_mo2_plus"
    for text in MOD_FILE_OPTIONS:
        if text.startswith(("desc_", "local_")) or text.endswith("_description"):
            assert str(_named(group, text).cget("foreground")) == GREY
    offsets = [_left(_named(group, text)) for text in (
        "check_mod_files", "check_auto_root_injector", "check_archive_file_installer", "check_fomod_archive_file_installer_mode")]
    assert offsets == [0, 22, 10, 32]


def test_export_has_one_file_format_and_its_options_in_order(app):
    page = app.collection_panel.export_page
    texts = _texts(_named(page, "mod_files_group"))
    assert texts == [
        "collection_export_include_mod_files", "local_mod_files_legal_notice",
        "check_vortex_fomod_to_mo2_plus", "desc_vortex_fomod_to_mo2_plus",
        "check_reconstruct_fomod", "desc_reconstruct_fomod",
        "collection_export_output_path", "browse", "collection_export_mod_files_archive", "browse",
    ]
    assert _texts(page).count("collection_export_include_mod_files") == 1
    for text in ("local_mod_files_legal_notice", "desc_vortex_fomod_to_mo2_plus", "desc_reconstruct_fomod"):
        assert str(_named(page, text).cget("foreground")) == GREY


def test_requires_and_recommends_is_an_option_of_its_own(app):
    panel = app.collection_panel
    exported, imported = panel.selection_vars["requires_recommends"], panel.import_selection_vars["requires_recommends"]
    before = exported.get(), imported.get(), panel.selection_vars["mod_rules"].get()
    panel.selection_checkboxes["requires_recommends"].invoke()
    assert (exported.get(), imported.get(), panel.selection_vars["mod_rules"].get()) == (not before[0], *before[1:])
    exported.set(before[0])


def test_matching_belongs_to_the_pages_and_appears_once(app):
    panel = app.collection_panel
    assert panel.matching_frames["export"].master is panel.export_page
    assert panel.matching_frames["import"].master is panel.import_options
    assert _texts(app.transfer_panel).count("transfer_matching_group") == 1
    for page in (panel.export_page, panel.import_options):
        assert _texts(page).count("collection_matching_group") == 1


def test_import_target_is_chosen_before_the_data(app):
    texts = _texts(app.collection_panel.import_options)
    assert texts.index("collection_import_target_group") < texts.index("collection_import_selection_group")


def test_workflow_is_only_as_high_as_its_page(app):
    info = app.collection_panel.workflow.pack_info()
    assert info["fill"] == "x" and not int(info["expand"])


def test_direct_database_is_preselected_in_collections(app):
    panel = app.collection_panel
    assert next(iter(panel._ACCESS_CHOICES)) == "direct_db"
    assert {panel.access_method_var.get(), panel.target_vortex_read_method_var.get()} == {"direct_db"}
    for radios in (panel.source_access_radios, panel.target_access_radios):
        assert str(radios[0].cget("value")) == "direct_db" and _text(radios[0]) == "collection_access_direct"


@pytest.mark.parametrize("target", ["mo2", "vortex_profile", "vortex_collection"])
def test_every_import_target_offers_mod_files_and_archives(app, tmp_path, target):
    panel = app.collection_panel
    archive = tmp_path / "pack.mods.zip"
    old = panel.import_target_var.get()
    try:
        panel.import_target_var.set(target)
        panel.mod_files_archive_path_var.set(str(archive))
        panel._sync_import_mod_files_option()
        assert str(panel.import_mod_files_check.cget("state")) == "disabled"
        archive.write_bytes(b"zip")
        panel._sync_import_mod_files_option()
        assert str(panel.import_mod_files_check.cget("state")) == "normal"
        for fomod, installer, state in ((True, True, "normal"), (False, True, "disabled"), (True, False, "disabled")):
            panel.import_selection_vars["fomod"].set(fomod)
            panel.archive_file_installer_var.set(installer)
            panel._sync_archive_installer_options()
            assert str(panel.import_archive_file_installer_check.cget("state")) == "normal"
            assert str(panel.import_fomod_archive_file_installer_mode_check.cget("state")) == state
    finally:
        panel.archive_file_installer_var.set(False)
        panel.import_selection_vars["fomod"].set(True)
        panel.mod_files_archive_path_var.set("")
        panel.import_target_var.set(old)


@pytest.mark.parametrize("direction", ["vortex_to_mo2", "mo2_to_vortex"])
def test_fomod_options_of_profile_transfer_depend_on_the_fomod_data_only(app, direction):
    panel = app.transfer_panel
    old = panel.current_direction_code
    checks = panel.transfer_selection_checkboxes
    try:
        panel.current_direction_code = direction
        panel.direct_vortex_var.set(True)
        for fomod, installer in ((True, True), (True, False), (False, True), (False, False)):
            panel.transfer_selection_vars["fomod"].set(fomod)
            panel.archive_file_installer_var.set(installer)
            panel._on_fomod_transfer_toggle()
            assert str(checks["fomod_archive_check"].cget("state")) == ("normal" if fomod else "disabled")
            assert str(panel.fomod_archive_file_installer_mode_check.cget("state")) == (
                "normal" if fomod and installer else "disabled")
    finally:
        panel.current_direction_code = old
        panel.transfer_selection_vars["fomod"].set(True)
        panel.archive_file_installer_var.set(False)
        panel._on_fomod_transfer_toggle()


# --- Collections: export and import -------------------------------------------------------------

def test_import_reads_json_packages_and_vortex_archives_only(app, tmp_path, monkeypatch, chosen, shown_messages):
    panel = app.collection_panel
    started: list = []
    monkeypatch.setattr(panel, "_collect_import_request", lambda *_args: started.append("request"))
    panel._browse_import_bundle()
    assert _patterns(chosen)[0] == "*.json" and not [item for item in _patterns(chosen) if "mvtb" in item]
    for name, accepted in (("old.mvtb", False), ("pack.json", True), ("pack.zip", True), ("pack.7z", True)):
        started.clear()
        shown_messages.clear()
        (tmp_path / name).write_bytes(b"{}")
        panel.profile_data_path_var.set(str(tmp_path / name))
        panel._start_import_worker()
        assert (started, shown_messages) == (
            (["request"], []) if accepted else ([], [("showwarning", "collection_profile_data_json_required")]))
    panel.profile_data_path_var.set("")


def test_import_lists_only_real_packages_of_the_collections_folder(app, monkeypatch):
    panel = app.collection_panel
    folder = panel.collections_directory
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("package.json", "other.json", "old.mvtb"):
        (folder / name).write_text("{}", "utf-8")
    monkeypatch.setattr(collection_gui, "is_mvtb_json_container", lambda path: Path(path).name == "package.json")
    panel._refresh_import_bundle_choices()
    assert [Path(value).name for value in panel.import_bundle_combo["values"]] == ["package.json"]
    for name in ("package.json", "other.json", "old.mvtb"):
        (folder / name).unlink()
    panel._refresh_import_bundle_choices()


@pytest.fixture
def export(app, tmp_path, monkeypatch):
    """Press "Export" for an MO2 profile; ``export.runs`` holds the arguments of the worker."""
    panel = app.collection_panel
    runs: list[tuple] = []
    monkeypatch.setattr(panel, "_request_manager_preflight", lambda _names, go: go([]))
    monkeypatch.setattr(panel, "_run_worker", lambda *args, **_options: runs.append(args))
    monkeypatch.setattr(collection_gui, "resolve_mo2_instance", lambda *_args: pytest.fail("read in the window"))
    panel.source_type_var.set("mo2_profile")
    panel.mo2_source_profile_var.set("P")
    panel.mo2_source_instance_var.set(r"\\slow-server\share\MO2")
    yield SimpleNamespace(panel=panel, runs=runs)
    panel.source_type_var.set("vortex_profile")
    for variable in (panel.mo2_source_profile_var, panel.mo2_source_instance_var, panel.export_output_path_var,
                     panel.export_base_dataset_path_var):
        variable.set("")


def test_export_button_writes_json_and_leaves_the_checks_to_the_worker(export, tmp_path, shown_messages):
    # The name without .json and the file that already exists are no business of the window.
    (tmp_path / "pack.json").write_text("{}", "utf-8")
    export.panel.export_output_path_var.set(str(tmp_path / "pack.mvtb"))
    export.panel._start_export_worker()
    assert shown_messages == []
    assert export.runs[0][0] == "collection-export" and export.runs[0][3] == str(tmp_path / "pack.json")
    context = SimpleNamespace(operation_details={}, logger=logging.getLogger("test.window"), progress=None)
    with pytest.raises(collection_gui.CollectionTransferError, match="already exists|legacy_source"):
        export.panel._export_bundle_worker(context, "mo2_profile", str(tmp_path / "pack.json"), {}, None, None,
                                           "", "", "", "", "P", "", "")
    assert (tmp_path / "pack.json").read_text("utf-8") == "{}"


def test_enrichment_never_writes_into_its_base(export, tmp_path, monkeypatch, chosen, shown_messages):
    base = tmp_path / "base.json"
    base.write_text("{}", "utf-8")
    monkeypatch.setattr(collection_gui, "is_mvtb_json_container", lambda _path: True)
    chosen.file = str(base)
    export.panel._source_texts[2][0].invoke()
    assert export.panel.export_base_dataset_path_var.get() == str(base.resolve())
    export.panel.export_output_path_var.set(str(base))
    export.panel._start_export_worker()
    assert export.runs == [] and [kind for kind, _text in shown_messages] == ["showwarning"]
    export.panel.export_output_path_var.set(str(tmp_path / "new.json"))
    export.panel._start_export_worker()
    assert export.runs[0][-1] == str(base.resolve())


def test_wabbajack_page_shows_its_actions_and_the_license(app, monkeypatch):
    opened: list[str] = []
    monkeypatch.setattr(collection_gui.webbrowser, "open_new_tab", opened.append)
    monkeypatch.setattr(collection_gui.webbrowser, "open", opened.append)
    page = app.collection_panel.wabbajack_page
    texts = [text for text in _texts(page) if text.startswith("wj_")]
    actions = ["wj_refresh_lists", "wj_open_readme", "wj_open_status_report", "wj_analyze_export_json",
               "wj_install_import_button", "wj_license_note", "wj_license_link"]
    assert [text for text in texts if text in actions] == actions
    _named(page, "wj_license_link").event_generate("<Button-1>")
    assert opened == ["https://github.com/wabbajack-tools/wabbajack/blob/main/LICENSE.txt"]


# --- progress and questions ---------------------------------------------------------------------

@pytest.mark.parametrize("page", ["transfer", "collection"])
def test_many_log_lines_never_block_the_window(app, monkeypatch, page):
    panel, module, kind = ((app.transfer_panel, transfer_gui, "log") if page == "transfer"
                           else (app.collection_panel, collection_gui, "log"))
    shown: list[str] = []
    delays: list[int] = []
    clock = iter(range(10 ** 6))
    monkeypatch.setattr(panel, "messages", queue.Queue())
    monkeypatch.setattr(panel, "_append_logs", lambda entries: shown.extend(entry[0] for entry in entries))
    monkeypatch.setattr(panel, "after", lambda delay, _callback: delays.append(delay))

    def drain(lines, tick):
        shown.clear()
        for line in lines:
            panel.messages.put((kind, line, logging.INFO))
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: next(clock) * tick))
        panel._drain()
        first, rest = len(shown), panel.messages.qsize()
        while panel.messages.qsize():
            panel._drain()
        return first, rest

    first, rest = drain([f"line {number}" for number in range(300)], 0.0)
    assert 0 < first <= 60 and rest == 300 - first and delays[0] <= 10
    assert shown == [f"line {number}" for number in range(300)], "no line is lost or moved"
    assert delays[-1] > 10, "without messages the window asks less often"
    # Long lines and a slow computer end a step earlier.
    long_line = "x" * 2000
    first, _rest = drain([long_line] * 50, 0.0)
    assert sum(map(len, shown[:first - 1])) < 12 * 1024
    first, _rest = drain([f"line {number}" for number in range(50)], 0.004)
    assert first <= 3


def test_question_about_an_open_manager_does_not_block_the_window(app):
    answers: list[bool] = []
    before = set(app.winfo_children())
    _show_centered_yes_cancel_async(app, "title", "prompt", "yes", "no", answers.append)
    dialog = next(iter(set(app.winfo_children()) - before))
    try:
        assert answers == [], "the function returns while the question is open"
        assert app.grab_current() is None and dialog.grab_status() is None
        _named(dialog, "yes").invoke()
        assert answers == [True] and not dialog.winfo_exists()
    finally:
        if dialog.winfo_exists():
            dialog.destroy()
    _show_centered_yes_cancel_async(app, "title", "prompt", "yes", "no", answers.append)
    _named(next(iter(set(app.winfo_children()) - before)), "no").invoke()
    assert answers == [True, False]


# --- Backup / Restore ---------------------------------------------------------------------------

def test_backup_page_explains_the_main_file_and_the_additional_zip(app):
    texts = _texts(_named(app.backup_page, "backup_restore_group"))
    wanted = ["backup_file", "backup_payload_file", "backup_payload_file_help", "backup_load",
              "backup_restore_mod_files", "backup_restore_downloads"]
    assert [text for text in texts if text in wanted] == wanted


def test_main_backup_must_be_an_mvtbackup_file(app, tmp_path, monkeypatch, chosen, shown_messages):
    monkeypatch.setattr(gui.threading, "Thread", lambda **_options: pytest.fail("a ZIP must not be read"))
    chosen.file = str(tmp_path / "backup_mod-files.zip")
    Path(chosen.file).write_bytes(b"PK")
    app._browse_backup_archive()
    assert _patterns(chosen) == ["*.mvtbackup"]
    assert shown_messages == [("showwarning", "backup_main_file_required")]
    assert app.loaded_backup_manifest is None and str(app.backup_restore_button.cget("state")) == "disabled"
    app.backup_archive_var.set("")


def test_additional_zip_has_its_own_dialog_and_reaches_the_restore(app, tmp_path, monkeypatch, chosen, shown_messages):
    main, payload = tmp_path / "b.mvtbackup", tmp_path / "moved.zip"
    main.write_bytes(b"main")
    payload.write_bytes(b"payload")
    chosen.file = str(payload)
    app._browse_backup_payload_archive()
    assert shown_messages == [("showinfo", "backup_payload_not_available")] and chosen.options == {}

    restored: list[dict] = []
    monkeypatch.setattr(gui, "restore_manager_backup", lambda *_args, **options: restored.append(options) or {})
    monkeypatch.setattr("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed", lambda **_options: None)
    monkeypatch.setattr(gui, "request_manager_close_async", lambda *_args, on_complete, **_options: on_complete([]))
    monkeypatch.setattr(gui.threading, "Thread", lambda *, target, args=(), kwargs=None, **_options: SimpleNamespace(
        start=lambda: target(*args, **(kwargs or {}))))
    monkeypatch.setattr(app, "messages", queue.Queue())
    app.log_dir_var.set(str(tmp_path / "logs"))
    app.backup_archive_var.set(str(main))
    app.loaded_backup_archive_path = main.resolve()
    app.loaded_backup_manifest = {"manager": "MO2", "roots": [], "backup_mode": "full", "backup_selection": {}, "additional_payloads": {
        "filename": "b_mod-files.zip", "size_bytes": payload.stat().st_size, "includes_mod_files": True,
        "includes_downloads": False}}
    try:
        app._browse_backup_payload_archive()
        assert _patterns(chosen) == ["*.zip"]
        app.restore_mod_files_var.set(True)
        app._start_manager_restore()
    finally:
        app._set_busy(False, "")
        app.worker_running = False
        app.loaded_backup_manifest = app.loaded_backup_archive_path = None
        for variable in (app.backup_archive_var, app.backup_payload_archive_var):
            variable.set("")
        app.restore_mod_files_var.set(False)
    assert [options["payload_archive_path"] for options in restored] == [payload.resolve()]
    assert restored[0]["restore_mod_files"] is True and restored[0]["restore_downloads"] is False


@pytest.mark.parametrize("answer", [True, False])
def test_backup_with_mod_files_asks_first(app, tmp_path, monkeypatch, answer):
    questions, runs = [], []
    monkeypatch.setattr("tkinter.messagebox.askyesno", lambda _title, text: questions.append(text) or answer)
    monkeypatch.setattr(gui, "request_manager_close_async", lambda *_args, on_complete, **_options: on_complete([]))
    monkeypatch.setattr(gui.threading, "Thread", lambda *, args, kwargs, **_options: SimpleNamespace(
        start=lambda: runs.append((args, kwargs))))
    app.backup_root_var.set(str(tmp_path))
    try:
        for ticked in (False, True):
            app.backup_include_mod_files_var.set(ticked)
            app._start_manager_backup()
            app._set_busy(False, "")
            app.worker_running = False
    finally:
        app.backup_include_mod_files_var.set(False)
        app.backup_root_var.set("")
    assert questions == ["backup_full_confirm_message"]
    assert [args[-1] for args, _options in runs] == ([False, True] if answer else [False])


# --- Delete & Clean -----------------------------------------------------------------------------

def test_manager_and_game_folder_cleanup_are_separate(app):
    options = _named(app.cleanup_page, "cleanup_options_group")
    manager, folder = _named(options, "cleanup_modmanager_group"), _named(options, "cleanup_gamefolder_group")
    checks = {name: [_text(item) for item in _shown(group) if isinstance(item, ttk.Checkbutton)]
              for name, group in (("manager", manager), ("folder", folder))}
    assert checks == {
        "manager": ["cleanup_disabled_option", "cleanup_all_option", "cleanup_not_installed_option",
                    "cleanup_game_category_option", "cleanup_category_and_folder_option"],
        "folder": ["cleanup_gamefolder_option"]}
    rows = _children(options)
    between = rows[rows.index(manager) + 1:rows.index(folder)]
    assert [type(item) for item in between] == [ttk.Separator]


def test_game_folders_are_searched_only_on_request(app):
    time.sleep(max(0.0, 0.4 - (time.monotonic() - app.built_at)))
    app.update()
    assert app.detections == []
    app._cleanup_widgets["detect_gamefolder"].invoke()
    assert app.detections == ["started"]
    app.detections.clear()


# --- Manage Skyrim version ----------------------------------------------------------------------

def test_skyrim_page_needs_no_key_and_has_only_its_current_buttons(app):
    panel = app.skyrim_version_panel
    texts = _texts(panel)
    assert not [text for text in texts if "nexus_key" in text or "api_key" in text]
    buttons = [_text(item) for item in _shown(panel) if isinstance(item, ttk.Button)]
    assert buttons == [
        "browse", "skyrim_vm_detect", "browse", "browse", "skyrim_vm_ref_sdt", "skyrim_vm_ref_legacy",
        "skyrim_vm_ref_bow", "skyrim_vm_ref_ssevss", "skyrim_vm_ref_sdm", "skyrim_vm_manual_download",
        "skyrim_vm_download_selected", "skyrim_vm_apply_selected_patch", "skyrim_vm_refresh_list"]


def test_skyrim_catalog_is_refreshed_without_the_internet(app, monkeypatch):
    monkeypatch.setattr("socket.socket.connect", lambda *_args: pytest.fail("no connection"))
    monkeypatch.setattr("urllib.request.urlopen", lambda *_args, **_options: pytest.fail("no request"))
    mapping = {("steam", "1.5.97", "1.6.640"): {"file_id": "1", "file_name": "a.zip"}}
    monkeypatch.setattr(skyrim_version_gui, "_load_ssevss_file_id_cache", lambda: mapping)
    panel = app.skyrim_version_panel
    old = panel.ssevss_remote_metadata
    _named(panel, "skyrim_vm_refresh_list").invoke()
    assert panel.ssevss_remote_metadata is mapping
    panel.ssevss_remote_metadata = old


def test_skyrim_progress_uses_the_display_of_profile_transfer(app, monkeypatch):
    panel = app.skyrim_version_panel
    assert type(panel.progress_display) is type(app.transfer_panel.progress_bar) is ProgressDisplay
    shown: list[tuple] = []
    monkeypatch.setattr(panel, "events", queue.Queue())
    monkeypatch.setattr(panel, "after", lambda *_args: None)
    monkeypatch.setattr(panel, "_set_progress_display",
                        lambda done, total, label, counter_text=None: shown.append((done, total, counter_text)))
    monkeypatch.setattr(panel, "_set_progress_indeterminate", lambda label: shown.append(("waiting", label)))
    panel.events.put(("file_progress", "copying", 3, 9))
    panel.events.put(("status", "busy"))
    panel._drain_events()
    assert shown[0][:2] == (3.0, 9.0) and shown[0][2]
    assert shown[-1] == ("waiting", "busy")
