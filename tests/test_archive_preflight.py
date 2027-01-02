from pathlib import Path

from mo2_vortex_bridge.archive_preflight import build_archive_preflight_plan


def test_archive_preflight_reconciles_three_categories_and_manual_items(tmp_path: Path):
    local = tmp_path / "local-mod.zip"
    local.write_bytes(b"archive")
    plan = build_archive_preflight_plan(
        [
            {"modRef": "installed", "name": "Installed Mod", "targetInstalled": True},
            {
                "modRef": "local", "name": "Local Mod", "archiveFileName": "local-mod.zip",
                "queueJob": {"jobId": "job-local", "archivePath": str(local)},
            },
            {
                "modRef": "download", "name": "Download Mod", "version": "1.2",
                "archiveFileName": "download-mod.7z", "nexusModId": 123,
                "nexusFileId": 456,
                "queueJob": {"jobId": "job-download", "nexusModId": 123, "nexusFileId": 456},
            },
            {"modRef": "manual", "name": "Manual Mod", "reason": "ambiguous archive", "ambiguous": True},
        ],
        target_manager="MO2",
        game_domain="skyrimse",
    )

    assert plan["counts"] == {
        "alreadyInstalled": 1,
        "archiveAvailable": 1,
        "downloadRequired": 1,
        "blockedManual": 1,
        "selectedTotal": 4,
        "installJobs": 2,
    }
    assert plan["categories"]["downloadRequired"][0]["modPageUrl"] == (
        "https://www.nexusmods.com/skyrimspecialedition/mods/123"
    )
    assert plan["blockedManual"][0]["reason"] == "ambiguous archive"


def test_archive_preflight_does_not_count_filename_only_as_downloadable():
    plan = build_archive_preflight_plan(
        [{
            "modRef": "filename-only", "name": "Filename only",
            "archiveFileName": "mod.7z", "nexusModId": 123,
            "queueJob": {"jobId": "bad-job", "nexusModId": 123},
        }],
        target_manager="Vortex",
        game_domain="skyrimse",
    )
    assert plan["counts"]["downloadRequired"] == 0
    assert plan["counts"]["blockedManual"] == 1
    assert plan["blockedManual"][0]["reason"] == "no_supported_download_identity"


def test_archive_preflight_rejects_unsafe_game_domain_for_links():
    plan = build_archive_preflight_plan(
        [{
            "modRef": "mod", "name": "Mod", "nexusModId": 123,
            "nexusFileId": 456,
            "queueJob": {"jobId": "download", "nexusModId": 123, "nexusFileId": 456},
        }],
        target_manager="Vortex",
        game_domain="https://evil.example/redirect",
    )
    assert plan["categories"]["downloadRequired"][0]["modPageUrl"] is None


def test_archive_preflight_links_the_website_entered_for_a_mod():
    page = "https://www.loverslab.com/files/file/5328-sexlab-animation-loader-sse/"
    nexus = "https://www.nexusmods.com/skyrimspecialedition/mods/7"
    rows = [
        ({"sourceUrl": page, "sourceKind": "website"}, page),
        # The website that was chosen wins over an additional Nexus ID.
        ({"sourceUrl": page, "sourceKind": "website", "nexusModId": 7}, page),
        ({"sourceUrl": page, "sourceKind": "nexus", "nexusModId": 7}, nexus),
        ({"sourceUrl": page, "sourceKind": "unknown", "nexusModId": -1}, page),
        ({"sourceUrl": "file:///C:/Windows/system32/calc.exe", "sourceKind": "website"}, None),
        ({"sourceUrl": "https://user:secret@example.org/mod", "sourceKind": "website"}, None),
        ({"sourceKind": "unknown"}, None),
    ]
    for item, expected in rows:
        for installed in (True, False):
            plan = build_archive_preflight_plan(
                [{"modRef": "m", "name": "Mod", "targetInstalled": installed, **item}],
                target_manager="MO2", game_domain="skyrimse",
            )
            row = (plan["categories"]["alreadyInstalled"] or plan["blockedManual"])[0]
            assert row["modPageUrl"] == expected, item


def test_profile_scoped_relationship_feature_preserves_other_collections_and_replaces_same_id():
    from mo2_vortex_bridge.collection_transfer import build_profile_scoped_relationship_feature

    existing = {
        "schemaVersion": 1,
        "collections": {
            "collection-a": {"collectionId": "collection-a", "rules": [{"type": "before"}]},
            "collection-b": {"collectionId": "collection-b", "rules": [{"type": "after"}]},
        },
    }
    rules = [{
        "type": "conflicts",
        "sourceModRef": "source-ref",
        "targetModRef": "target-ref",
        "sourceRule": {"type": "conflicts"},
    }]
    result = build_profile_scoped_relationship_feature(existing, "collection-a", "New name", rules)
    assert result["collections"]["collection-a"]["collectionName"] == "New name"
    assert result["collections"]["collection-a"]["rules"] == rules
    assert result["collections"]["collection-b"] == existing["collections"]["collection-b"]
    assert existing["collections"]["collection-a"]["rules"] == [{"type": "before"}]


def test_native_collection_profile_metadata_pass_disables_global_mod_rules():
    from mo2_vortex_bridge.collection_gui import _native_collection_profile_transfer_selection

    selected = _native_collection_profile_transfer_selection({
        "mod_rules": True, "plugins": True, "dependencies": True, "fomod": True,
    })
    assert selected["mod_rules"] is False
    assert selected["plugins"] is True
    assert selected["dependencies"] is True
    assert selected["fomod"] is True


def test_dialog_opens_the_mods_that_will_be_installed(tmp_path, monkeypatch):
    import tkinter as tk
    from tkinter import ttk

    import pytest

    from mo2_vortex_bridge import archive_preflight_ui

    archive = tmp_path / "Local.zip"
    archive.write_bytes(b"x")
    items = [
        {"modRef": "a", "name": "Installed", "targetInstalled": True, "reason": "matched"},
        {"modRef": "b", "name": "Local", "reason": "unmatched", "nexusModId": 7,
         "queueJob": {"jobId": "1", "archivePath": str(archive)}},
    ]
    download = {"modRef": "c", "name": "Remote", "queueJob": {"jobId": "2", "nexusModId": 7, "nexusFileId": 8}}
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    seen = []

    def look(dialog):
        notebook = next(child for child in dialog.winfo_children() if isinstance(child, ttk.Notebook))
        tab = notebook.nametowidget(notebook.select())
        tree = next(child for child in tab.winfo_children() if isinstance(child, ttk.Treeview))
        texts = [str(child.cget("text")) for frame in dialog.winfo_children()
                 if isinstance(frame, ttk.Frame) and not isinstance(frame, ttk.Notebook)
                 for child in frame.winfo_children() if isinstance(child, ttk.Label)]
        seen.append(([(tree.item(row, "text"), tree.item(row, "values")[2]) for row in tree.get_children()],
                     any(text.startswith("No downloads are needed") and text.endswith(": 1") for text in texts)))
        dialog.destroy()

    monkeypatch.setattr(tk.Toplevel, "wait_window", look)
    try:
        for rows in (items, [*items, download]):
            plan = build_archive_preflight_plan(rows, target_manager="Vortex", game_domain="skyrimse")
            archive_preflight_ui.show_archive_preflight_dialog(root, plan)
    finally:
        root.destroy()
    assert seen == [([("Local", "Ready")], True), ([("Remote", "Download it first")], False)]
    assert plan["categories"]["archiveAvailable"][0]["modPageUrl"] == "https://www.nexusmods.com/skyrimspecialedition/mods/7"


# ---- downloads that arrive while the list is open ----
def _zip_file(path, content=b"data"):
    import zipfile

    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("textures/a.dds", content)
    return path


def _watcher(folder, *names, **sizes):
    from mo2_vortex_bridge.download_watch import DownloadWatcher

    return DownloadWatcher([{"modRef": name, "archiveFileName": name, "expectedFileSize": sizes.get("size")}
                            for name in names], folder)


def _two_scans(watcher):
    first = watcher.scan()
    return first + watcher.scan()


def test_finished_download_is_found_by_its_archive_name(tmp_path):
    from mo2_vortex_bridge.download_watch import DownloadWatcher

    path = _zip_file(tmp_path / "Some Mod-12-1-0.ZIP")
    _zip_file(tmp_path / "Other.zip")
    before = path.read_bytes()
    size = path.stat().st_size
    items = [{"modRef": "a", "archiveFileName": r"D:\Downloads\some mod-12-1-0.zip", "expectedFileSize": str(size)},
             {"modRef": "b", "archiveFileName": "Some Mod-12-1-0.zip", "expectedFileSize": size + 1},
             {"modRef": "c", "archiveFileName": None}, {"modRef": "d", "archiveFileName": "Missing.7z"}]
    watcher = DownloadWatcher(items, tmp_path)
    assert watcher.scan() == [], "one look cannot tell whether the file still grows"
    assert watcher.scan() == [{"modRef": "a", "path": str(path), "sizeDiffers": False},
                              {"modRef": "b", "path": str(path), "sizeDiffers": True}]
    assert watcher.scan() == [] and set(watcher.missing) == {"d"}
    assert path.read_bytes() == before


def test_unfinished_download_is_not_taken(tmp_path):
    path = tmp_path / "Mod.zip"
    complete = _zip_file(tmp_path / "source.bin", b"x" * 5000).read_bytes()
    watcher = _watcher(tmp_path, "Mod.zip")
    (tmp_path / "Mod.zip.crdownload").write_bytes(complete)
    assert _two_scans(watcher) == []
    path.write_bytes(b"")  # Firefox reserves the name with an empty file
    assert _two_scans(watcher) == []
    path.write_bytes(complete)  # the partial file is still there
    assert _two_scans(watcher) == []
    (tmp_path / "Mod.zip.crdownload").unlink()
    path.write_bytes(complete[:len(complete) // 2])  # stopped in the middle
    assert _two_scans(watcher) == []
    path.write_bytes(complete)
    assert [item["path"] for item in _two_scans(watcher)] == [str(path)]


def test_copy_number_of_the_browser_is_ignored_only_on_the_file(tmp_path):
    copy = _zip_file(tmp_path / "Mod (1).zip")
    assert [item["path"] for item in _two_scans(_watcher(tmp_path, "Mod.zip"))] == [str(copy)]
    # "Mod (1).zip" is the archive of another mod here.
    assert [item["modRef"] for item in _two_scans(_watcher(tmp_path, "Mod.zip", "Mod (1).zip"))] == ["Mod (1).zip"]
    assert _two_scans(_watcher(tmp_path, "Mod (2).zip")) == []
    exact = _zip_file(tmp_path / "Mod.zip", b"other content")
    assert [item["path"] for item in _two_scans(_watcher(tmp_path, "Mod.zip", size=copy.stat().st_size))] == [str(copy)]
    assert [item["path"] for item in _two_scans(_watcher(tmp_path, "Mod.zip"))] == [str(exact)]


def test_unreachable_download_folder_is_not_an_error(tmp_path):
    assert _two_scans(_watcher(tmp_path / "gone", "Mod.zip")) == []


def test_mod_from_a_website_waits_for_its_download():
    from mo2_vortex_bridge.archive_preflight import watched_items

    page = {"sourceUrl": "https://www.loverslab.com/files/file/1-a/", "sourceKind": "website"}
    plan = build_archive_preflight_plan([
        {"modRef": "web", "name": "Web", "archiveFileName": "Web.7z", "queueJob": {"expectedFileSize": 5}, **page},
        {"modRef": "name", "name": "Name", "archiveFileName": "Name.7z", "queueJob": {"jobId": "1"}},
        {"modRef": "no-name", "name": "No name", **page},
        {"modRef": "installed", "name": "Installed", "archiveFileName": "I.7z", "targetInstalled": True},
    ], target_manager="Vortex", game_domain="skyrimse")
    assert [item["name"] for item in plan["categories"]["downloadRequired"]] == ["Web"]
    assert [item["name"] for item in plan["blockedManual"]] == ["Name", "No name"]
    assert [(item["name"], item["expectedFileSize"]) for item in watched_items(plan)] == [("Web", 5), ("Name", None)]


def test_open_dialog_takes_over_a_download(tmp_path, monkeypatch):
    import logging
    import time
    import tkinter as tk
    from tkinter import ttk

    import pytest

    from mo2_vortex_bridge import archive_preflight_ui
    from mo2_vortex_bridge.download_watch import with_downloaded_archives

    jobs = [{"sourceModRef": "a", "sourceModName": "A", "archivePath": None, "nexusModId": 7, "nexusFileId": 8},
            {"sourceModRef": "b", "sourceModName": "B", "archivePath": None}]
    plan = build_archive_preflight_plan([
        {"modRef": "a", "name": "A", "archiveFileName": "A.zip", "queueJob": jobs[0]},
        {"modRef": "b", "name": "B", "archiveFileName": "B.zip", "queueJob": jobs[1]},
    ], target_manager="MO2", game_domain="skyrimse")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    monkeypatch.setattr(archive_preflight_ui, "_SCAN_SECONDS", 0.05)
    monkeypatch.setattr(archive_preflight_ui, "windows_downloads_folder", lambda: tmp_path)
    seen = {}

    def use(dialog):
        _zip_file(tmp_path / "B.zip")
        notebook = next(child for child in dialog.winfo_children() if isinstance(child, ttk.Notebook))
        end = time.monotonic() + 10
        while plan["counts"]["archiveAvailable"] < 1 and time.monotonic() < end:
            dialog.update()
            time.sleep(0.02)
        seen["tabs"] = [notebook.tab(tab, "text").rsplit(" ", 1)[1] for tab in notebook.tabs()]
        tree = next(child for child in notebook.nametowidget(notebook.tabs()[1]).winfo_children()
                    if isinstance(child, ttk.Treeview))
        seen["rows"] = [(tree.item(row, "text"), tree.item(row, "values")[2]) for row in tree.get_children()]
        buttons = [button for frame in dialog.winfo_children() for button in frame.winfo_children()
                   if isinstance(button, ttk.Button)]
        next(button for button in buttons if button.cget("text") == "Install now").invoke()

    monkeypatch.setattr(tk.Toplevel, "wait_window", use)
    try:
        assert archive_preflight_ui.show_archive_preflight_dialog(root, plan)
    finally:
        root.destroy()
    assert seen == {"tabs": ["(0)", "(1)", "(1)", "(0)"], "rows": [("B", "Found in the Downloads folder")]}
    assert plan["counts"] == {"alreadyInstalled": 0, "archiveAvailable": 1, "downloadRequired": 1,
                              "blockedManual": 0, "selectedTotal": 2, "installJobs": 2}
    ready = with_downloaded_archives({"archivePreflightPlan": plan, "archiveInstallQueueJobs": jobs},
                                     logging.getLogger("test"))
    assert [job["archivePath"] for job in ready] == [None, str(tmp_path / "B.zip")]
    assert jobs[1]["archivePath"] is None
