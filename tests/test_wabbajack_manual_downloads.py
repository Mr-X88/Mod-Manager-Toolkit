"""Missing Wabbajack archives: recognition, reuse of local copies and the list."""
from __future__ import annotations

import json
import logging
import threading
import tkinter as tk
import zipfile
from types import SimpleNamespace

import pytest

from mo2_vortex_bridge import wabbajack, wabbajack_downloads as downloads, wabbajack_plan
from mo2_vortex_bridge import wabbajack_downloads_ui as ui
from mo2_vortex_bridge.collection_gui import CollectionTransferPanel
from mo2_vortex_bridge.wabbajack import xxhash64_base64
from mo2_vortex_bridge.wabbajack_plan import ModPlan, WabbajackPlan

LOGGER = logging.getLogger("test.wabbajack.downloads")
POPUP = "https://www.nexusmods.com/Core/Libs/Common/Widgets/DownloadPopUp?id={}&game_id=1704"


def _nexus(name: str, content: bytes, file_id: int = 5) -> dict:
    return {"Name": name, "Size": len(content), "Hash": xxhash64_base64(content), "State": {
        "$type": "NexusDownloader, Wabbajack.Lib", "GameName": "SkyrimSpecialEdition", "ModID": 12, "FileID": file_id}}


def _list_file(path, archives):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("modlist", json.dumps({"Name": "List", "Archives": archives, "Directives": []}))
    return path


@pytest.fixture(autouse=True)
def empty_hash_cache():
    downloads._hash_cache.clear()


def _archives(tmp_path, rows):
    return downloads.required_archives(_list_file(tmp_path / "list.wabbajack", rows))


def test_large_blocks_hash_like_the_reference_implementation() -> None:
    data = bytes(range(251)) * 41
    expected = wabbajack.XXHash64()
    for offset in range(0, len(data) - 31, 32):
        expected._consume_block(data[offset:offset + 32])
    expected.total_len = len(data)
    expected.buffer.extend(data[len(data) // 32 * 32:])
    assert xxhash64_base64(data) == expected.wabbajack_base64()


def test_required_archives_skip_game_files_and_build_pages(tmp_path) -> None:
    rows = [
        _nexus("A.7z", b"a", 77),
        {"Name": "MO2.7z", "Size": 1, "Hash": "x", "State": {
            "$type": "NexusDownloader, Wabbajack.Lib", "GameName": "ModdingTools", "ModID": 874, "FileID": 3835}},
        {"Name": "Skyrim.esm", "Size": 1, "Hash": "x", "State": {"$type": "GameFileSourceDownloader, Wabbajack.Lib"}},
        {"Name": "M.zip", "Size": 1, "Hash": "x", "State": {
            "$type": "ManualDownloader, Wabbajack.Lib", "Url": "https://www.example.org/m"}},
        {"Name": "H.zip", "Size": 1, "Hash": "x", "State": {
            "$type": "HttpDownloader, Wabbajack.Lib", "Url": "https://example.org/h.zip"}},
        {"Name": "Bad.zip", "Size": 1, "Hash": "x", "State": {
            "$type": "ManualDownloader, Wabbajack.Lib", "Url": "file:///C:/Windows/system32/calc.exe"}},
    ]
    result = {row["name"]: row for row in _archives(tmp_path, rows)}
    assert set(result) == {"A.7z", "MO2.7z", "M.zip", "H.zip", "Bad.zip"}
    assert result["A.7z"]["link"] == "https://www.nexusmods.com/skyrimspecialedition/mods/12?tab=files&file_id=77"
    assert "/site/mods/874" in result["MO2.7z"]["link"]
    assert (result["M.zip"]["source"], result["M.zip"]["automatic"]) == ("example.org", False)
    assert result["H.zip"]["automatic"] is True
    assert result["Bad.zip"]["link"] == ""


def test_installer_output_is_read_in_both_forms() -> None:
    links = downloads.manual_download_links([
        "00:00:19.165 [ERROR] (Wabbajack.CLI.Verbs.Install) 2 files must be downloaded by hand into C:\\D:",
        f"Enhanced Map (v2) 57176.zip (30,1MB) - Nexus Mods: {POPUP.format(1)}",
        "    Press Slow download on this page",
        "00:00:19.175 [ERROR] Better Weather.7z (989B): Nexus Mods only allows automated downloads for premium accounts",
        f"  {POPUP.format(2)}",
        "  Press Slow download on this page",
    ])
    assert links == {"enhanced map (v2) 57176.zip": POPUP.format(1), "better weather.7z": POPUP.format(2)}
    assert downloads.manual_download_links(["Disk full", "https://example.org"]) is None


def test_only_archives_with_the_right_content_are_copied(tmp_path) -> None:
    root, mo2 = tmp_path / "root", tmp_path / "mo2"
    mo2.mkdir()
    good = mo2 / "renamed (1).7z"
    good.write_bytes(b"good archive")
    (mo2 / "B.7z").write_bytes(b"other content")
    (mo2 / "C.7z.crdownload").write_bytes(b"unfinished")
    archives = _archives(tmp_path, [
        _nexus("A.7z", b"good archive"), _nexus("B.7z", b"right content"), _nexus("C.7z", b"unfinished")])

    missing, copied = downloads.reuse_local_archives(archives, root, [mo2, tmp_path / "gone"], LOGGER)

    assert ([item["name"] for item in missing], copied) == (["B.7z", "C.7z"], 1)
    assert [path.name for path in root.iterdir()] == ["A.7z"]
    assert good.read_bytes() == b"good archive"
    assert len(list(mo2.iterdir())) == 3


def test_wrong_file_in_download_folder_is_found_on_the_strict_check_and_kept(tmp_path) -> None:
    root, mo2 = tmp_path / "root", tmp_path / "mo2"
    root.mkdir(), mo2.mkdir()
    (root / "A.7z").write_bytes(b"wrong")
    archives = _archives(tmp_path, [_nexus("A.7z", b"right")])
    assert downloads.reuse_local_archives(archives, root, [mo2], LOGGER) == ([], 0)
    assert len(downloads.reuse_local_archives(archives, root, [mo2], LOGGER, verify_existing=True)[0]) == 1
    (mo2 / "A.7z").write_bytes(b"right")
    assert downloads.reuse_local_archives(archives, root, [mo2], LOGGER, verify_existing=True) == ([], 1)
    assert sorted(path.read_bytes() for path in root.iterdir()) == [b"right", b"wrong"]


def test_names_from_a_list_cannot_leave_the_download_folder(tmp_path) -> None:
    root, mo2 = tmp_path / "a" / "root", tmp_path / "mo2"
    mo2.mkdir()
    (mo2 / "x").write_bytes(b"data")
    archives = _archives(tmp_path, [_nexus("..\\..\\evil.7z", b"data")])
    assert downloads.reuse_local_archives(archives, root, [mo2], LOGGER) == ([], 1)
    assert len(list(root.iterdir())) == 1
    assert not (tmp_path / "evil.7z").exists()


def test_cancelling_a_copy_leaves_no_partial_file(tmp_path) -> None:
    root, mo2 = tmp_path / "root", tmp_path / "mo2"
    mo2.mkdir()
    (mo2 / "A.7z").write_bytes(b"data")
    calls = []

    def cancel() -> None:
        calls.append(1)
        if len(calls) > 1:
            raise InterruptedError
    with pytest.raises(InterruptedError):
        downloads.reuse_local_archives(
            _archives(tmp_path, [_nexus("A.7z", b"data")]), root, [mo2], LOGGER, check_cancelled=cancel)
    assert list(root.iterdir()) == []


def _installer(monkeypatch, tmp_path, lines, code=3):
    process = SimpleNamespace(
        stdout=iter(line + "\n" for line in lines), poll=lambda: code, wait=lambda timeout=None: code)
    monkeypatch.setattr(wabbajack.subprocess, "Popen", lambda *_args, **_kwargs: process)
    cli = tmp_path / "wabbajack-cli.exe"
    cli.write_bytes(b"x")
    source = _list_file(tmp_path / "list.wabbajack", [])
    wabbajack.run_official_installer(cli, source, tmp_path / "install", tmp_path / "downloads")


def test_installer_reports_manual_downloads_without_leaving_an_empty_folder(tmp_path, monkeypatch) -> None:
    with pytest.raises(downloads.ManualDownloadsRequired) as caught:
        _installer(monkeypatch, tmp_path, [
            "1 files must be downloaded by hand", f"A.7z (1,0MB) - Nexus Mods: {POPUP.format(1)}"])
    assert caught.value.links == {"a.7z": POPUP.format(1)}
    assert not (tmp_path / "install").exists()


def test_other_installer_errors_stay_errors(tmp_path, monkeypatch) -> None:
    with pytest.raises(RuntimeError, match="Disk full") as caught:
        _installer(monkeypatch, tmp_path, ["Disk full"])
    assert not isinstance(caught.value, downloads.ManualDownloadsRequired)


def _run_import(monkeypatch, tmp_path, rows, previous=None, installer=None):
    originals = tmp_path / "originals"
    originals.mkdir(exist_ok=True)
    name = wabbajack.original_list_filename({"title": "List"})
    directives = [{"$type": "FromArchive, Wabbajack.Lib", "To": f"mods\\{row['Name']}\\a.esp",
                   "ArchiveHashPath": [row["Hash"], "a.esp"], "Hash": "x", "Size": 1} for row in rows]
    with zipfile.ZipFile(originals / name, "w") as archive:
        archive.writestr("modlist", json.dumps({"Name": "List", "Archives": rows, "Directives": directives}))
    monkeypatch.setattr(wabbajack, "verify_original_list", lambda *_args: {})
    monkeypatch.setattr(wabbajack_plan, "_match_target", lambda *_args: {})
    starts = []

    def run(*_args, **_kwargs):
        starts.append(1)
        return installer()
    monkeypatch.setattr("mo2_vortex_bridge.wabbajack_installer.install_list", run)
    panel = SimpleNamespace(
        app=SimpleNamespace(project_root=tmp_path), _t=lambda key, **_values: key,
        _confirm_profile_overwrite=lambda _context, _target, args: (*args, "asked"),
        _wabbajack_finalize_worker=lambda _context, _prepared, name: {"finished": name})
    context = SimpleNamespace(
        logger=LOGGER, progress=lambda *_args: None, cancel_event=threading.Event(), check_cancelled=lambda: None)
    record = {"title": "List", "canInstall": True, "game": "skyrimspecialedition"}
    options = {"args": ["x", {}, []], "include_mod_files": True}
    result = CollectionTransferPanel._wabbajack_import_worker(
        panel, context, record, "mo2", options, "cli", str(originals), str(tmp_path / "wj"), False,
        [str(tmp_path / "browser")], previous)
    assert options["args"] == ("x", {}, [], "asked"), "the overwrite question comes before the downloads"
    return result, len(starts)


def test_import_shows_the_list_and_continues_after_the_download(tmp_path, monkeypatch) -> None:
    (tmp_path / "browser").mkdir()
    (tmp_path / "browser" / "have.7z").write_bytes(b"have")
    rows = [_nexus("have.7z", b"have"), _nexus("need.7z", b"needed")]

    def blocked():
        raise downloads.ManualDownloadsRequired("x", {"need.7z": POPUP.format(9)})

    result, starts = _run_import(monkeypatch, tmp_path, rows, installer=blocked)
    plan = result["pendingManualDownloads"]
    assert starts == 0, "nothing is installed before the user saw the list"
    assert ([item["name"] for item in plan.missing], plan.reused, plan.confirmed) == (["need.7z"], 1, False)
    assert "nexusmods" not in repr(result)

    plan.opened.add("need.7z")
    plan.confirmed = True
    result, starts = _run_import(monkeypatch, tmp_path, rows, plan, blocked)
    assert starts == 0, "the installer must not run while files are known to be missing"
    plan = result["pendingManualDownloads"]
    assert (plan.opened, plan.confirmed) == ({"need.7z"}, False)

    (tmp_path / "browser" / "need (1).7z").write_bytes(b"needed")
    result, starts = _run_import(monkeypatch, tmp_path, rows, plan, blocked)
    plan = result["pendingManualDownloads"]
    assert (starts, plan.missing) == (0, []), "checking again never starts the installation"
    plan.confirmed = True
    result, starts = _run_import(
        monkeypatch, tmp_path, rows, plan, lambda: {"profileName": "Main"})
    assert (result, starts) == ({"finished": "Main"}, 1)
    assert (tmp_path / "wj" / "need.7z").read_bytes() == b"needed"


@pytest.fixture(scope="module")
def tk_root():
    for _attempt in range(3):
        try:
            root = tk.Tk()
            break
        except tk.TclError:
            continue
    else:
        pytest.skip("no display")
    root.withdraw()
    yield root
    root.destroy()


def _mod(name, link="", **values):
    archive = {"name": name, "size": 2048, "hash": name, "source": "Nexus Mods", "link": link, "automatic": False}
    if values.pop("local", False):
        archive["path"] = name
    return ModPlan(name, [archive], **values)


def _plan(tmp_path, mods, **values):
    return WabbajackPlan(
        missing=[item for mod in mods for item in mod.archives if not item.get("path") and not mod.supplied],
        downloads_root=str(tmp_path), mods=mods, **values)


def test_window_walks_through_the_pages_and_opens_only_web_links(tmp_path, monkeypatch, tk_root) -> None:
    opened = []
    monkeypatch.setattr(ui.webbrowser, "open", opened.append)
    plan = _plan(tmp_path, [_mod("A", POPUP.format(1)), _mod("B", "file:///C:/x.exe"), _mod("C", POPUP.format(3))])
    dialog = ui.WabbajackPlanDialog(tk_root, plan, lambda key, **_values: key, [])
    try:
        for _step in plan.mods:
            dialog.open_selected()
        assert opened == [POPUP.format(1), POPUP.format(3)]
        assert plan.opened == {"A", "C"}
        assert dialog.trees["download"].set("1", "state") == "wj_manual_state_no_link"
        assert str(dialog.continue_button.cget("state")) == "disabled"
        dialog.accept()
        assert (dialog.action, dialog.window.winfo_exists()) == ("", 1), "files are still missing"
        dialog.recheck()
        assert dialog.action == "recheck"
    finally:
        dialog.window.destroy()


def test_window_sorts_the_mods_and_explains_every_status(tmp_path, tk_root) -> None:
    link = POPUP.format(1)
    mods = [
        _mod("none", link, local=True, fomod="none"),
        _mod("complete", link, local=True, fomod="complete"),
        _mod("missing", link, local=True, fomod="missing"),
        _mod("variant", link, local=True, fomod="complete", target="Mod", same_choice=False),
        _mod("changed", link, local=True, fomod="none", changed=True),
        _mod("later", link),
        _mod("skip", link, fomod="complete", target="Mod", same_choice=True, supplied=True),
        _mod("differs", link, target="Mod", identical=False, supplied=True),
    ]
    plan = _plan(tmp_path, mods)
    dialog = ui.WabbajackPlanDialog(tk_root, plan, lambda key, **_values: key, [])

    def ways():
        return {mod.folder: dialog.trees[name].set(str(index), "way").removeprefix("wj_plan_way_")
                for name, rows in dialog.rows.items() for index, (mod, _archive) in enumerate(rows)}
    try:
        assert {name: [mod.folder for mod, _archive in rows] for name, rows in dialog.rows.items()} == {
            "download": ["later"], "local": ["none", "complete", "missing", "variant", "changed"],
            "installed": ["skip", "differs"]}
        assert ways() == {
            "none": "files", "complete": "files", "missing": "files", "variant": "variant", "changed": "files",
            "later": "files", "skip": "skip", "differs": "skip"}
        assert [ui.mod_explanation(plan, mod).removeprefix("wj_plan_text_") for mod in mods] == [
            "none", "complete", "missing", "variant", "changed", "unknown", "skip", "skip_differs"]
    finally:
        dialog.window.destroy()


def test_window_shows_what_is_left_and_offers_the_programs(tmp_path, tk_root) -> None:
    started = []
    texts = lambda key, **values: f"{key} {values}" if values else key  # noqa: E731
    plan = _plan(tmp_path, [_mod("A", POPUP.format(1)), _mod("B", POPUP.format(2))])
    dialog = ui.WabbajackPlanDialog(tk_root, plan, texts, [], {"wj_external_wabbajack": started.append})
    try:
        assert dialog.remaining.cget("text") == "wj_manual_remaining {'count': 2, 'size': '4.0 KB'}"
        button = next(item for item in dialog.remaining.master.winfo_children() if item is not dialog.remaining)
        button.invoke()
        assert started == [dialog.window]
    finally:
        dialog.window.destroy()
    dialog = ui.WabbajackPlanDialog(tk_root, _plan(tmp_path, [_mod("A", local=True, fomod="none")]), texts, [])
    try:
        assert dialog.remaining.cget("text") == "wj_manual_complete"
        dialog.continue_button.invoke()
        assert dialog.action == "continue"
    finally:
        dialog.window.destroy()
    finished = _plan(tmp_path, [_mod("A", local=True, fomod="none")])
    finished.installed = True
    finished.request = ("record", "mo2")
    finished.game_folder, finished.game_version, finished.list_game_version = "D:/V3", "1.5.97.0", "1.7.104.0"
    finished.game_files_absent = ["Update.esm"]
    dialog = ui.WabbajackPlanDialog(tk_root, finished, texts, [])
    try:
        assert dialog.remaining.cget("text") == "wj_external_ready"
        shown = [str(item.cget("text")) for frame in dialog.window.winfo_children()
                 for item in frame.winfo_children() if item.winfo_class() == "TLabel"]
        assert "wj_game_folder {'manager': 'MO2', 'folder': 'D:/V3', 'version': '1.5.97.0'}" in shown
        warning = next(text for text in shown if "wj_game_version_differs" in text)
        assert "1.7.104.0" in warning and "wj_game_files_absent {'count': 1, 'files': 'Update.esm'}" in warning
    finally:
        dialog.window.destroy()


@pytest.mark.parametrize("action", ["recheck", "continue", ""])
def test_panel_goes_on_only_when_the_user_wants_it(tmp_path, monkeypatch, action) -> None:
    def show(_parent, _plan, _translate, folders, downloads):
        folders.append("D:/extra")
        offered.append(list(downloads))
        return action
    offered = []
    monkeypatch.setattr(ui, "show_wabbajack_plan_dialog", show)
    runs, logs = [], []
    panel = SimpleNamespace(
        _wabbajack_archive_folders=lambda: ["D:/known"], _wabbajack_extra_archive_folders=[],
        _t=lambda key, **_values: key, status_var=SimpleNamespace(set=logs.append),
        _append_log=lambda *_args: None,
        _run_wabbajack_import=lambda *args: runs.append(args))
    for missing, text in (([], "wj_plan_cancelled"), ([{}], "wj_manual_paused")):
        runs.clear(), logs.clear()
        plan = WabbajackPlan(
            missing=missing, downloads_root=str(tmp_path), install_root="D:/own", request=("record", "mo2"))
        CollectionTransferPanel._continue_wabbajack_downloads(panel, plan)
        assert (runs, logs) == (([(plan.request, plan)], []) if action else ([], [text]))
        assert plan.confirmed is (action == "continue")
    assert offered == [[], ["wj_external_wabbajack"]]
    assert panel._wabbajack_extra_archive_folders[0] == "D:/extra"
