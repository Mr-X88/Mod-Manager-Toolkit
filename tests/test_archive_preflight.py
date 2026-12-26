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


def test_native_vortex_collection_archive_installer_creates_collection_before_native_queue():
    source = (
        Path(__file__).resolve().parents[1]
        / "src" / "mo2_vortex_bridge" / "collection_gui.py"
    ).read_text(encoding="utf-8")
    branch = source.index('if target == "vortex_collection":')
    archive_branch = source.index("if archive_file_installer:", branch)
    collection_create = source.index("create_vortex_collection_from_bundle(", archive_branch)
    queue_launch = source.index("launch_vortex_archive_queue(", archive_branch)
    assert 'selection.pop("mvtb_archive_file_installer", False)' in source
    assert "profile_scoped_rule_storage=True" in source[archive_branch:queue_launch]
    assert collection_create < queue_launch
    assert "wait_for_vortex_archive_queue(" in source[archive_branch:]
    assert "pre_resolved_mod_ids_partial=True" in source[archive_branch:]
    assert "selection=native_collection_profile_selection" in source[archive_branch:]
    assert "planned_profile_id != str(profile_id)" in source[archive_branch:]
    assert "read_vortex_archive_queue(queue_path)" in source[archive_branch:]
    assert "queue_payload.get(\"targetProfileId\")" in source[archive_branch:]
    assert "planning_only=True" in source[archive_branch:]
    assert "_request_worker_profile_destination_choice" in source[archive_branch:]
    assert "targetChoice" in source[archive_branch:]


def test_native_collection_import_keeps_profile_storage_and_checks_global_rules():
    source = (
        Path(__file__).resolve().parents[1]
        / "src" / "mo2_vortex_bridge" / "collection_transfer.py"
    ).read_text(encoding="utf-8")
    assert "if not profile_scoped_rule_storage:" in source
    assert '"mmtProfileRelationships"' in source
    assert '"modRules": sanitize_collection_value(native_collection_rules_for_record)' in source
    assert 'native_collection_document["modRules"] = deepcopy(native_collection_rules_for_record)' in source
    assert "original_global_mod_rules" in source
    assert "changed_global_rule_owners" in source
    assert "loadOrderRulesDeferredToProfile" in source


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



def test_vortex_planning_only_pass_returns_before_database_write():
    source = (
        Path(__file__).resolve().parents[1]
        / "src" / "mo2_vortex_bridge" / "vortex_database.py"
    ).read_text(encoding="utf-8")
    start = source.index("def migrate_mo2_profile_to_vortex_direct_db(")
    planning = source.index("if planning_only:", start)
    assert planning < source.index("transfer.back_up_database(", start)
    assert planning < source.index("_write_records(transfer", start)
    assert '"operation": "vortex_profile_import_planned"' in source



def test_archive_installer_manual_resolution_does_not_fall_back_to_folder_copy():
    root = Path(__file__).resolve().parents[1] / "src" / "mo2_vortex_bridge"
    mo2_source = (root / "transfer.py").read_text(encoding="utf-8")
    vortex_source = (root / "vortex_direct.py").read_text(encoding="utf-8")
    assert '"archive_manual_resolution_required"' in mo2_source
    assert "When the Archive file Installer is selected, do not silently" in mo2_source
    assert '"archive_manual_resolution_required"' in vortex_source
    assert "folder staging was intentionally not used as a fallback" in vortex_source
    assert "the currently installed target version was preserved without folder-copy fallback" in vortex_source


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
    assert seen == [([("Local", "Ready")], True), ([("Remote", "Nexus download queued")], False)]
    assert plan["categories"]["archiveAvailable"][0]["modPageUrl"] == "https://www.nexusmods.com/skyrimspecialedition/mods/7"
