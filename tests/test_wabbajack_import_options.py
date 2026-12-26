"""The Wabbajack tab offers the same target and import options as Collections."""
from __future__ import annotations

import json
import logging
import time
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from types import SimpleNamespace

import pytest

from mo2_vortex_bridge import collection_gui
from mo2_vortex_bridge.collection_gui import (
    _WABBAJACK_BUNDLE, _WABBAJACK_MOD_FILES, CollectionTransferPanel,
)

ROOT = Path(__file__).resolve().parents[1]
ENGLISH = json.loads((ROOT / "languages" / "en.json").read_text(encoding="utf-8"))["translations"]


@pytest.fixture(scope="module")
def tk_root():
    # One window for all tests: starting Tcl again and again fails at random on Windows.
    for attempt in range(5):
        try:
            root = tk.Tk()
            break
        except tk.TclError as exc:
            error = exc
            time.sleep(0.2)
    else:
        pytest.skip(f"no display: {error}")
    root.withdraw()
    yield root
    root.destroy()


@pytest.fixture
def panel(tk_root, tmp_path, monkeypatch):
    root = tk_root
    monkeypatch.setattr(CollectionTransferPanel, "_find_existing_mo2_instance", lambda _self: "")
    monkeypatch.setattr(CollectionTransferPanel, "_load_collections_matching_rows", lambda _self: [])
    monkeypatch.setattr(CollectionTransferPanel, "_load_wabbajack_gallery_cache", lambda _self: None)
    monkeypatch.setattr(collection_gui, "resolve_mo2_instance", lambda value: Path(value))
    notebook = ttk.Notebook(root)
    app = SimpleNamespace(
        _t=lambda key, **values: ENGLISH.get(key, key).format(**values) if values else ENGLISH.get(key, key),
        project_root=tmp_path, shared_vortex_user_data_path="", main_notebook=notebook, collection_page=None,
        _remember_vortex_user_data=lambda *_args, **_kwargs: None,
    )
    created = CollectionTransferPanel(app, root)
    created.pack(fill="both", expand=True)
    created.warnings = []
    monkeypatch.setattr(collection_gui.messagebox, "showwarning", lambda *args, **_kwargs: created.warnings.append(args))
    yield created
    created.destroy()
    notebook.destroy()


def _open(panel, page) -> None:
    panel.workflow.select(page)
    panel._on_workflow_tab_changed()


def test_all_import_options_move_to_the_opened_tab(panel) -> None:
    options = str(panel.import_options)
    _open(panel, panel.wabbajack_page)
    slaves = [str(item) for item in panel.wabbajack_page.pack_slaves()]
    assert slaves.index(options) < slaves.index(str(panel.wabbajack_import_button))
    for widget in (panel.import_target_combo, panel.import_mod_files_check, panel.import_backup_check,
                   panel.matching_frames["import"], *panel.import_selection_checkboxes.values()):
        assert str(widget).startswith(options + ".")
    _open(panel, panel.import_page)
    assert options in [str(item) for item in panel.import_page.pack_slaves()]
    assert options not in [str(item) for item in panel.wabbajack_page.pack_slaves()]


def test_each_tab_keeps_its_own_values(panel) -> None:
    _open(panel, panel.import_page)
    before = {name: variable.get() for name, variable in panel._import_mode_variables().items()}
    assert before["include_mod_files"] is False

    _open(panel, panel.wabbajack_page)
    assert panel.import_target_var.get() == "mo2"
    assert panel.include_mod_files_var.get() is True
    assert panel.target_mo2_profile_var.get() == "Wabbajack_Imported"
    panel.import_selection_vars["categories"].set(False)
    panel.new_collection_name_var.set("Mine")

    _open(panel, panel.export_page)
    _open(panel, panel.import_page)
    assert {name: variable.get() for name, variable in panel._import_mode_variables().items()} == before
    _open(panel, panel.wabbajack_page)
    assert panel.import_selection_vars["categories"].get() is False
    assert panel.new_collection_name_var.get() == "Mine"


def test_wabbajack_import_never_uses_the_archive_installer(panel) -> None:
    _open(panel, panel.import_page)
    panel.import_target_display_var.set(panel._t("collection_import_target_mo2"))
    panel._on_import_target_changed()
    panel.include_mod_files_var.set(True)
    panel.archive_file_installer_var.set(True)
    assert not panel.include_mod_files_var.get(), "a normal import still uses one of them"

    assert panel.import_archive_file_installer_check.winfo_manager()

    _open(panel, panel.wabbajack_page)
    for target in ("mo2", "vortex_profile", "vortex_collection"):
        panel.import_target_display_var.set(panel._t(panel._IMPORT_TARGET_CHOICES[target]))
        panel._on_import_target_changed()
        assert not panel.archive_file_installer_var.get()
        assert not panel.import_archive_file_installer_check.winfo_manager(), "MMT installs the mods itself"
    assert panel.include_mod_files_var.get()

    _open(panel, panel.import_page)
    assert panel.import_archive_file_installer_check.winfo_manager()
    assert panel.archive_file_installer_var.get() and not panel.include_mod_files_var.get()


@pytest.mark.parametrize("target", ["mo2", "vortex_profile", "vortex_collection"])
def test_mod_files_can_only_be_chosen_with_an_archive(panel, tmp_path, target) -> None:
    def state() -> str:
        return str(panel.import_mod_files_check.cget("state"))

    archive = tmp_path / "Export.mods.zip"
    archive.write_bytes(b"zip")
    _open(panel, panel.import_page)
    panel.import_target_display_var.set(panel._t(panel._IMPORT_TARGET_CHOICES[target]))
    panel._on_import_target_changed()
    assert state() == "disabled"
    panel.mod_files_archive_path_var.set(str(archive))
    assert state() == "normal" and not panel.include_mod_files_var.get()
    panel.include_mod_files_var.set(True)

    _open(panel, panel.wabbajack_page)
    panel.mod_files_archive_path_var.set("")
    assert state() == "normal" and panel.include_mod_files_var.get(), "a list brings its own files"
    _open(panel, panel.import_page)
    assert state() == "disabled" and not panel.include_mod_files_var.get()

    panel.mod_files_archive_path_var.set(str(archive))
    panel.include_mod_files_var.set(True)
    panel.mod_files_archive_path_var.set(str(tmp_path / "missing.zip"))
    assert state() == "disabled" and not panel.include_mod_files_var.get()


@pytest.mark.parametrize("target", ["mo2", "vortex_profile"])
def test_start_passes_the_chosen_options_on(panel, monkeypatch, target) -> None:
    runs, managers = [], []
    monkeypatch.setattr(panel, "_run_worker", lambda *args, **kwargs: runs.append((args, kwargs)))
    monkeypatch.setattr(panel, "_wabbajack_archive_folders", lambda: ["D:/a"])
    monkeypatch.setattr(
        panel, "_request_manager_preflight", lambda names, done: (managers.append(names), done(["approved"])))
    monkeypatch.setattr(panel, "_refresh_target_vortex_profiles", lambda **_kwargs: True)
    _open(panel, panel.wabbajack_page)
    panel.wabbajack_selected_list = {"title": "List", "canInstall": True}
    monkeypatch.setattr(panel, "_wabbajack_selected", lambda: panel.wabbajack_selected_list)
    monkeypatch.setattr(panel, "_installed_wabbajack", lambda: "found.exe")
    panel.target_mo2_var.set("D:/MO2")
    panel.target_vortex_user_data_var.set("D:/Vortex")
    panel.import_target_display_var.set(panel._t(panel._IMPORT_TARGET_CHOICES[target]))
    panel._on_import_target_changed()
    panel.import_selection_vars["categories"].set(False)
    panel.matching_rows = [["name"]]

    panel._start_wabbajack_import()

    assert panel.warnings == []
    assert managers == [("MO2",) if target == "mo2" else ("Vortex",)]
    (operation, _worker, _record, sent_target, data, *_rest), kwargs = runs[0]
    assert _rest[0] == "found.exe"
    assert (operation, sent_target, data["include_mod_files"]) == ("wabbajack-import", target, True)
    assert kwargs["manager_names_to_close"] == ["approved"]
    assert _WABBAJACK_MOD_FILES in data["args"] and [["name"]] in data["args"]
    assert data["args"][-1]["categories"] is False
    assert "Wabbajack_Imported" in data["args"]


def test_choosing_a_list_preselects_its_vortex_game(panel) -> None:
    panel._target_vortex_games = {"Fallout 4 (fallout4)": "fallout4"}
    panel._select_target_vortex_game("fallout4")
    assert panel._selected_target_game_id() == "fallout4"
    panel._select_target_vortex_game("starfield")
    assert panel._selected_target_game_id() == "starfield"


@pytest.mark.parametrize(("target", "args", "name", "archive"), [
    ("mo2", ("D:/MO2", "My MO2", _WABBAJACK_MOD_FILES, True, [], True, {}), "My MO2", ""),
    ("vortex_profile", ("D:/V", "skyrimse", "My Profile", _WABBAJACK_MOD_FILES, True, "", [], True, {}),
     "My Profile", "zip"),
    ("vortex_collection", ("D:/V", "skyrimse", "p1", "My Collection", "", _WABBAJACK_MOD_FILES, True, [], True, {},
                           False), "My Collection", "zip"),
])
@pytest.mark.parametrize("with_files", [True, False])
def test_finalize_uses_the_collections_import(tmp_path, monkeypatch, target, args, name, archive, with_files) -> None:
    install = tmp_path / "install"
    profile = install / "profiles" / "Main"
    (install / "mods" / "A").mkdir(parents=True)
    profile.mkdir(parents=True)
    (profile / "modlist.txt").write_text("+A\n", encoding="utf-8")
    zip_file = tmp_path / "bridge.mods.zip"
    calls = []

    def attach(*_args, **_kwargs):
        zip_file.write_bytes(b"zip")
        return {"modFilesArchive": str(zip_file)}

    def run_import(_self, context, bundle, sent_target, *arguments):
        calls.append((bundle, sent_target, arguments, getattr(context, "source_mods_root", None)))
        return {"destination": "somewhere"}

    base = "mo2_vortex_bridge."
    monkeypatch.setattr(base + "collection_transfer.inspect_wabbajack_local_fomod_inputs", lambda *_a, **_k: {})
    monkeypatch.setattr(base + "collection_transfer.attach_collection_mod_files_archive", attach)
    monkeypatch.setattr(collection_gui, "attach_collection_mod_files_archive", attach)
    monkeypatch.setattr(base + "transfer.export_mo2_bundle", lambda *_a, **_k: {})
    monkeypatch.setattr(base + "mo2_instance.mo2_instance_paths", lambda root: {"mods": Path(root) / "mods"})
    monkeypatch.setattr(CollectionTransferPanel, "_import_bundle_worker", run_import)
    panel = CollectionTransferPanel.__new__(CollectionTransferPanel)
    panel._t = lambda key, **_values: key
    context = SimpleNamespace(
        logger=logging.getLogger("test"), progress=lambda *_args: None, check_cancelled=lambda: None)
    result = panel._wabbajack_finalize_worker(context, {
        "record": {"title": "List"}, "target": target,
        "targetData": {"args": args, "include_mod_files": with_files},
        "tempRoot": str(install), "bundlePath": str(tmp_path / "bridge.mvtb"), "downloadsRoot": str(tmp_path),
        "originalFile": str(tmp_path / "list.wabbajack"), "gameDomain": "skyrimspecialedition", "installResult": {},
    }, "Main")

    bundle, sent_target, arguments, mods_root = calls[0]
    assert (Path(bundle).name, sent_target) == ("bridge.mvtb", target)
    assert _WABBAJACK_MOD_FILES not in arguments and _WABBAJACK_BUNDLE not in arguments
    assert (str(zip_file) in arguments) is (with_files and archive == "zip")
    assert (mods_root is not None) is (with_files and target == "mo2")
    assert (result["targetName"], result["destination"]) == (name, "somewhere")
    assert not zip_file.exists()
    assert install.exists() is not with_files, "an install whose mods were not transferred must be kept"


@pytest.mark.parametrize("fails", [False, True])
def test_wabbajack_mods_really_arrive_in_the_mo2_target(tmp_path, monkeypatch, fails) -> None:
    """Run export and import for real; only the FOMOD preflight is replaced."""
    def instance(root: Path) -> Path:
        (root / "mods").mkdir(parents=True)
        (root / "profiles").mkdir()
        (root / "ModOrganizer.ini").write_text("[General]\ngameName=Skyrim Special Edition\n", encoding="utf-8")
        return root

    source, target = instance(tmp_path / "install"), instance(tmp_path / "target")
    for name in ("A", "B"):
        (source / "mods" / name / "textures").mkdir(parents=True)
        (source / "mods" / name / "textures" / "x.dds").write_bytes(name.encode() * 50)
        (source / "mods" / name / "meta.ini").write_text("[General]\nversion=1.0\n", encoding="utf-8")
    (source / "profiles" / "Main").mkdir()
    (source / "profiles" / "Main" / "modlist.txt").write_text("+B\n+A\n", encoding="utf-8")
    base = "mo2_vortex_bridge."
    monkeypatch.setattr(base + "collection_transfer.inspect_wabbajack_local_fomod_inputs", lambda *_a, **_k: {})
    monkeypatch.setattr(base + "vortex_direct.ensure_mod_managers_closed", lambda **_kwargs: None)
    monkeypatch.setattr(base + "backup_manager.new_pre_transfer_backup_path", lambda _name: tmp_path / "b.mvtbackup")
    if fails:
        def broken(*_args, **_kwargs):
            raise OSError("disk full")
        monkeypatch.setattr(collection_gui, "import_bundle_to_mo2_profile", broken)
    panel = CollectionTransferPanel.__new__(CollectionTransferPanel)
    panel._t = lambda key, **_values: key
    context = SimpleNamespace(
        logger=logging.getLogger("test"), progress=lambda *_args: None, check_cancelled=lambda: None)
    prepared = {
        "record": {"title": "List"}, "target": "mo2",
        "targetData": {"include_mod_files": True, "args": (
            str(target), "Imported", _WABBAJACK_MOD_FILES, True, [], True, dict(collection_gui.DEFAULT_SELECTION))},
        "tempRoot": str(source), "bundlePath": str(tmp_path / "bridge.mvtb"), "downloadsRoot": str(tmp_path),
        "originalFile": str(tmp_path / "list.wabbajack"), "gameDomain": "skyrimspecialedition", "installResult": {},
    }
    if fails:
        with pytest.raises(OSError, match="disk full"):
            panel._wabbajack_finalize_worker(context, prepared, "Main")
        assert (source / "mods" / "A" / "textures" / "x.dds").is_file()
        assert Path(context.rollback_backup_path).is_file()
        return
    result = panel._wabbajack_finalize_worker(context, prepared, "Main")
    assert result["targetName"] == "Imported"
    assert (target / "mods" / "A" / "textures" / "x.dds").read_bytes() == b"A" * 50
    assert (target / "mods" / "B" / "textures" / "x.dds").read_bytes() == b"B" * 50
    lines = (target / "profiles" / "Imported" / "modlist.txt").read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if line[:1] == "+"] == ["+B", "+A"]
    assert (tmp_path / "b.mvtbackup").is_file()
    assert not source.exists()


def test_page_asks_for_neither_wabbajack_nor_a_nexus_key(panel) -> None:
    def fields(widget):
        for child in widget.winfo_children():
            if child.winfo_class() == "TEntry":
                yield str(child.cget("textvariable"))
            yield from fields(child)

    _open(panel, panel.wabbajack_page)
    shown = set(fields(panel.wabbajack_page))
    assert {str(panel.wabbajack_originals_var), str(panel.wabbajack_downloads_var)} <= shown
    assert not [key for key in ENGLISH if key.startswith("wj_nexus_key") or key in {"wj_cli_label", "wj_cli_help"}]
    assert not any(hasattr(panel, name) for name in ("nexus_key_var", "wabbajack_cli_var"))
