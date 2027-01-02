# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Every route of a Collection import and of Profile Transfer: the steps and what they receive.

The real workers run. Only the functions that read or write a manager are
recorded, so a wrong order or a forgotten option is noticed on every route.
"""
from __future__ import annotations

import json
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_transfer_options_take_effect import DOMAIN, GAME, LOG, SELECTION, _mo2, _package, _Vortex

from mo2_vortex_bridge import (
    archive_installer, backup_manager, bundle, collection_gui, collection_transfer, download_watch,
    plugin_activation, transfer_gui, vortex_database, vortex_direct, wabbajack_plan,
)
from mo2_vortex_bridge.collection_transfer import CollectionTransferError
from mo2_vortex_bridge.headless_run import Answers
from mo2_vortex_bridge.selection import DEFAULT_SELECTION

ROWS = [["name", "version"]]
JOBS = [{"sourceModRef": "queued", "status": "completed", "installedModId": "new-mod"},
        {"sourceModRef": "broken", "status": "failed"}]
STATE = {"persistent": {"profiles": {"id2": {"name": "TT2", "gameId": GAME}}}}


class Steps(list):
    """The recorded calls as (name, arguments, options)."""

    def names(self) -> list[str]:
        return [name for name, _args, _options in self]

    def options(self, name: str) -> list[dict]:
        return [options for step, _args, options in self if step == name]


@pytest.fixture
def steps(tmp_path, monkeypatch):
    found = Steps()

    def record(owner, function, name=None, result=None):
        def call(*args, **options):
            found.append((name or function, args, options))
            return result(*args, **options) if callable(result) else result
        monkeypatch.setattr(owner, function, call)

    def quiet(owner, function, result=None):
        monkeypatch.setattr(owner, function, lambda *_args, **_options: result)

    def backup(_manager, _root, output_path=None, **_options):
        Path(output_path).write_bytes(b"backup")
        return {"path": str(output_path), "file_count": 1, "total_bytes": 6}

    record(backup_manager, "create_manager_backup", "backup", backup)
    record(backup_manager, "restore_manager_backup", "restore", lambda *_args, **_options: {"restored_roots": []})
    quiet(backup_manager, "new_pre_transfer_backup_path", tmp_path / "kept.mvtbackup")
    quiet(backup_manager, "default_backup_directory", tmp_path)
    record(archive_installer, "install_archives", "install", lambda *_args, **_options: {"finished": True, "jobs": JOBS})
    quiet(archive_installer, "VortexTarget")
    quiet(archive_installer, "Mo2Target")
    monkeypatch.setattr(download_watch, "with_downloaded_archives", lambda pending, _logger: pending)
    quiet(vortex_direct, "ensure_mod_managers_closed")
    for module in (collection_gui, transfer_gui):
        quiet(module, "is_root_builder_installed", False)
        quiet(module, "user_root_mod_list_root", tmp_path)
        record(module, "lower_current_thread_priority", "low priority")
        record(module, "clear_stale_vortex_leveldb_lock", "lock")
        record(module, "load_vortex_leveldb_state", "read", lambda *_args: STATE)
    found.record, found.quiet = record, quiet
    return found


def _pending(**options):
    """The first pass into a Vortex profile, which leaves two mods to the archive installer."""
    done = not options.get("archive_file_installer")
    table = [{"sourceRef": "known", "target": {"storageKey": "old-mod"}}]
    if done:
        table += [{"sourceRef": "queued", "target": {"storageKey": "new-mod"}}]
    return {"operation": "done" if done else "vortex_archive_installation_pending", "gameId": GAME, "status": "created",
            "report": {"profileId": "id2", "modMappingTable": table, "fomodVersionMatching": {"first": not done}}}


# --- Collection import --------------------------------------------------------------------------

@pytest.fixture
def collection(steps, tmp_path, monkeypatch):
    """Import a package through the real worker; returns the answers and the steps."""
    extracted = {"modsRoot": tmp_path / "out" / "mods", "mods": [{"ref": "m"}], "filesIncluded": 1, "bytesExtracted": 2}
    steps.record(collection_gui, "inspect_bundle", "inspect", {})
    steps.record(collection_gui, "close_running_mod_managers", "close", [])
    steps.record(collection_gui, "find_vortex_collection_by_name", "find")
    steps.record(collection_gui, "enable_vortex_profile_management", "enable profiles")
    steps.record(collection_gui, "extract_collection_mod_files_archive", "extract", extracted)
    steps.record(collection_gui, "plan_collection_mo2_mod_file_refs", "plan files", {"m"})
    steps.record(vortex_direct, "plan_collection_vortex_mod_file_refs", "plan files", {"m"})
    steps.record(vortex_direct, "import_collection_mod_files_to_vortex", "import files",
                 {"modIdBySourceRef": {"m": "from-zip"}})
    steps.record(vortex_direct, "rollback_collection_mod_files_from_vortex", "undo files")
    steps.record(collection_gui, "import_bundle_to_mo2_profile", "mo2 profile", lambda *_args, **_options: {})
    steps.record(collection_gui, "import_bundle_to_vortex_profile", "vortex profile", lambda *_args, **options: _pending(**options))
    steps.record(collection_gui, "create_vortex_collection_from_bundle", "collection",
                 lambda *_args, **_options: {"status": "created"})
    steps.quiet(collection_gui, "load_collection_state", (STATE, tmp_path, "direct_db"))
    steps.quiet(collection_gui, "vortex_profile_management_enabled", True)
    steps.quiet(collection_gui, "is_mvtb_json_container", True)
    steps.quiet(collection_gui, "_resolve_vortex_game_id", GAME)
    steps.quiet(collection_gui, "find_vortex_profile_by_name")
    steps.quiet(collection_gui, "_vortex_work_folders", (tmp_path, [tmp_path / "vortex-downloads"]))
    steps.quiet(collection_gui, "prepare_collection_bundle_for_root_injector")
    steps.quiet(collection_gui, "bundle_with_mod_folders", ({}, {}))
    steps.quiet(bundle, "read_bundle_contents", ({}, {}))
    steps.quiet(collection_transfer, "_extract_profile_members", ([], []))
    steps.quiet(wabbajack_plan, "same_file_targets", {})
    mo2 = tmp_path / "MO2"
    for name in ("mods", "profiles", "downloads"):
        (mo2 / name).mkdir(parents=True)
    (mo2 / "ModOrganizer.ini").write_text("[General]\ngameName=Skyrim Special Edition\n", "utf-8")
    package = tmp_path / "c.json"
    package.write_text("{}", "utf-8")

    def run(target, *, files=False, yes=True, package=package.name, **selection):
        (tmp_path / package).write_text("{}", "utf-8")
        options = {**DEFAULT_SELECTION, "mod_files": files, "mvtb_order_rule_storage": "global", **selection}
        args = {
            "mo2": (str(mo2), "N", "side.zip", files, ROWS, True, options),
            "vortex_profile": (str(tmp_path), GAME, "N", "side.zip", files, "", ROWS, True, options),
            "vortex_collection": (str(tmp_path), GAME, "id2", "My list", "", "side.zip", files, ROWS, True, options, False),
        }[target]
        answers = Answers(yes)
        panel = object.__new__(collection_gui.CollectionTransferPanel)
        vars(panel).update(
            app=SimpleNamespace(project_root=tmp_path, _take_deferred_scan_logs=list), messages=answers,
            _cancel_event=threading.Event(), _t=lambda key, **_values: key,
            _progress_tracking_state={"operation": "collection-import", "phase_index": 0, "last_percent": 0,
                                      "phase_total": 6, "last_emit_time": 0.0})
        manager = "MO2" if target == "mo2" else "Vortex"
        panel._worker("collection-import", panel._import_bundle_worker, (str(tmp_path / package), target, *args), (manager,))
        return answers
    return run


TARGETS = ["mo2", "vortex_profile", "vortex_collection"]
START = ["low priority", "close"]


@pytest.mark.parametrize("installer", [False, True])
@pytest.mark.parametrize("files", [False, True])
@pytest.mark.parametrize("target", TARGETS)
def test_import_saves_the_settings_but_never_the_mods_of_the_target(collection, steps, target, files, installer):
    answers = collection(target, files=files, mvtb_archive_file_installer=installer)
    assert answers.status == "completed", answers.message
    names = steps.names()
    assert names[:2] == START
    writes = {"mo2 profile", "vortex profile", "collection", "import files", "extract", "install"}
    assert names.count("backup") == 1
    assert not writes & set(names[:names.index("backup")]), "the backup comes first"
    options = steps.options("backup")[0]
    assert (options["include_mod_files"], options["include_downloads"], options["selection"]["mod_files"]) == (False,) * 3


def test_mo2_import_unpacks_the_mods_first(collection, steps, tmp_path):
    collection("mo2", files=True)
    names = steps.names()
    assert names[names.index("backup"):] == ["backup", "plan files", "extract", "mo2 profile"]
    extract, result = steps.options("extract")[0], steps.options("mo2 profile")[0]
    unpacked_to = next(args for name, args, _options in steps if name == "extract")[2]
    assert Path(unpacked_to).is_relative_to(tmp_path), "the mods are unpacked on the drive of the target"
    assert extract["include_mod_refs"] == {"m"} and extract["download_folders"] == [tmp_path / "MO2" / "downloads"]
    assert result["source_mods_root"] == tmp_path / "out" / "mods" and result["include_mod_files"] is True
    steps.clear()
    collection("mo2")
    assert "extract" not in steps.names()
    assert steps.options("mo2 profile")[0]["source_mods_root"] is None


def test_profile_management_is_switched_on_after_the_backup(collection, steps):
    enabled: list[bool] = []
    steps.record(collection_gui, "enable_vortex_profile_management", "enable profiles", lambda *_args: enabled.append(True))
    steps.record(collection_gui, "vortex_profile_management_enabled", "check profiles", lambda _state: bool(enabled))
    steps.record(vortex_direct, "load_vortex_leveldb_state", "read", STATE)
    answers = collection("vortex_profile")
    assert answers.status == "completed", answers.message
    names = [name for name in steps.names() if name in {"backup", "enable profiles", "vortex profile"}]
    assert names == ["backup", "enable profiles", "vortex profile"]


@pytest.mark.parametrize("fomod, mode, expected", [(True, True, True), (True, False, False), (False, True, False)])
def test_vortex_profile_gets_the_metadata_after_the_archives(collection, steps, tmp_path, fomod, mode, expected):
    answers = collection("vortex_profile", files=True, fomod=fomod, mvtb_archive_file_installer=True,
                         mvtb_fomod_archive_file_installer_mode=mode)
    assert [name for name in steps.names() if name in {"vortex profile", "install"}] == [
        "vortex profile", "install", "vortex profile"]
    first, second = steps.options("vortex profile")
    assert first["archive_file_installer"] is True and first["fomod_archive_file_installer_mode"] is expected
    assert first["include_mod_files"] is True and first["download_folders"] == [tmp_path / "vortex-downloads"]
    assert first["fomod_version_matching"] is True
    # The second pass writes the data of the installed mods only and matches no FOMOD again.
    assert {key: second[key] for key in ("include_mod_files", "archive_file_installer", "fomod_version_matching",
                                         "fomod_archive_file_installer_mode")} == dict.fromkeys((
        "include_mod_files", "archive_file_installer", "fomod_version_matching", "fomod_archive_file_installer_mode"), False)
    assert second["preserve_native_fomod_refs"] == ["queued"]
    assert second["post_install_matching_scope_by_ref"]["queued"] == ["new-mod"]
    report = answers.result["report"]
    assert report["fomodVersionMatching"] == {"first": True}
    assert report["postInstallModMatching"]["fomodVersionMatchingRerun"] is False
    assert report["postInstallModMatching"]["newlyInstalledRefs"] == ["queued"]
    assert answers.result["archiveInstallation"]["confirmedInstalled"] == 1


def test_native_collection_links_the_unpacked_mods(collection, steps, tmp_path):
    assert collection("vortex_collection", files=True).status == "completed"
    names = steps.names()
    assert names == [*START, "lock", "read", "find", "inspect", "backup", "plan files", "extract", "import files", "collection"]
    assert steps.options("extract")[0]["download_folders"] == [tmp_path / "vortex-downloads"]
    files, created = steps.options("import files")[0], steps.options("collection")[0]
    assert files["move_source_files"] is True and files["selection"]["mod_rules"] is False
    assert created["pre_resolved_mod_ids"] == {"m": "from-zip"}
    assert created["mod_files_root"] is None and created["mod_files_index"] is None
    assert created["profile_scoped_rule_storage"] is True and created["order_rule_storage"] == "global"


def test_native_collection_exists_before_its_archives_are_installed(collection, steps, tmp_path):
    assert collection("vortex_collection", files=True, mvtb_archive_file_installer=True).status == "completed"
    names = steps.names()
    assert names[names.index("backup"):] == [
        "backup", "vortex profile", "collection", "plan files", "extract", "import files", "collection",
        "vortex profile", "install", "vortex profile", "collection"]
    plan, second_plan, final = steps.options("vortex profile")
    assert plan["planning_only"] is second_plan["planning_only"] is True and not final.get("planning_only")
    assert all(options["selection"]["mod_rules"] is False for options in (plan, second_plan, final))
    assert steps.options("extract")[0]["download_folders"] == [tmp_path / "vortex-downloads"]
    assert steps.options("import files")[0]["move_source_files"] is True
    created = steps.options("collection")
    assert {options["profile_scoped_rule_storage"] for options in created} == {True}
    assert created[1]["pre_resolved_mod_ids"] == {"m": "from-zip"}
    assert created[-1]["pre_resolved_mod_ids_partial"] is True
    assert created[-1]["pre_resolved_mod_ids"] == {"known": "old-mod", "queued": "new-mod"}


def test_native_collection_stops_when_the_plan_is_for_another_profile(collection, steps):
    steps.record(collection_gui, "import_bundle_to_vortex_profile", "vortex profile",
                 lambda *_args, **_options: {"report": {"profileId": "other"}})
    assert collection("vortex_collection", mvtb_archive_file_installer=True).status == "failed"
    assert not {"collection", "install"} & set(steps.names())


def test_failed_collection_removes_the_unpacked_mods_again(collection, steps):
    def fail(*_args, **_options):
        raise OSError("disk full")
    steps.record(collection_gui, "create_vortex_collection_from_bundle", "collection", fail)
    answers = collection("vortex_collection", files=True)
    assert (answers.status, answers.message) == ("failed", "disk full")
    assert steps.names()[-3:] == ["collection", "undo files", "restore"]


@pytest.mark.parametrize("yes", [True, False])
def test_existing_collection_is_asked_for_after_closing_vortex_and_before_the_backup(collection, steps, yes):
    steps.record(collection_gui, "find_vortex_collection_by_name", "find", ("key", {}))
    answers = collection("vortex_collection", yes=yes)
    names = steps.names()
    assert names[:5] == [*START, "lock", "read", "find"]
    if yes:
        assert answers.status == "completed" and names[5:] == ["inspect", "backup", "collection"]
        assert steps.options("collection")[0]["overwrite_existing_collection"] is True
    else:
        assert answers.status == "cancelled" and names[5:] == []


@pytest.mark.parametrize("files", [False, True])
def test_package_reaches_the_profile_writer_complete(tmp_path, monkeypatch, files):
    """``import_bundle_to_vortex_profile`` passes every choice on to the writer."""
    received: dict = {}
    monkeypatch.setattr(collection_transfer, "inspect_bundle", lambda *_args: {})
    monkeypatch.setattr(collection_transfer, "resolve_vortex_user_data_folder", Path)
    monkeypatch.setattr(collection_transfer, "_extract_profile_members", lambda *_args: ([], []))
    monkeypatch.setattr(collection_transfer, "bundle_with_mod_folders", lambda *_args: ({}, {}))
    monkeypatch.setattr(collection_transfer, "extract_collection_mod_files_archive", lambda *_args, **options: (
        received.update(unpacked=options), {"mods": [], "modsRoot": tmp_path})[1])
    monkeypatch.setattr(bundle, "read_bundle_contents", lambda *_args: ({}, {}))
    monkeypatch.setattr(vortex_direct, "plan_collection_vortex_mod_file_refs", lambda *_args, **_options: {"m"})
    operation = "vortex_archive_installation_pending" if files else "created"
    monkeypatch.setattr(vortex_database, "migrate_mo2_profile_to_vortex_direct_db",
                        lambda *_args, **options: received.update(options) or {"operation": operation})
    scope = {"queued": ["new-mod"]}
    result = collection_transfer.import_bundle_to_vortex_profile(
        tmp_path / "c.json", tmp_path, GAME, "N", LOG, include_mod_files=files,
        selection={"fomod": files}, archive_file_installer=True, fomod_archive_file_installer_mode=True,
        preserve_native_fomod_refs=["queued"], post_install_matching_scope_by_ref=scope, download_folders=[tmp_path / "d"])
    assert received["move_source_files"] is files and received["archive_file_installer"] is True
    assert received["fomod_archive_file_installer_mode"] is files, "without the FOMOD data there are no saved choices"
    assert received["preserve_native_fomod_refs"] == ["queued"]
    assert received["post_install_matching_scope_by_ref"] is scope
    if files:
        assert received["unpacked"]["download_folders"] == [tmp_path / "d"]
        assert result["operation"] == operation, "the worker has to see that archives are waiting"
    else:
        assert result["operation"] == "collection_bundle_to_vortex_profile"


def test_import_stops_at_a_json_file_of_another_program(collection, steps):
    steps.quiet(collection_gui, "is_mvtb_json_container", False)
    answers = collection("mo2", package="list.json")
    assert answers.status == "failed" and not {"backup", "mo2 profile"} & set(steps.names())


def test_enriched_dataset_is_a_new_file(tmp_path):
    source = _mo2(tmp_path / "MO2")
    (tmp_path / "base").mkdir()
    base = _package(tmp_path / "base", source)
    before = {path.name: path.read_bytes() for path in base.parent.iterdir()}
    panel = object.__new__(collection_gui.CollectionTransferPanel)
    vars(panel).update(collections_directory=tmp_path / "collections", _request_worker_mo2_fomod_plus_notice=lambda _info: None)
    context = SimpleNamespace(operation_details={}, logger=LOG, progress=None, cancel_cleanup_paths=[])

    def export(output, **options):
        return panel._export_bundle_worker(
            context, "mo2_profile", str(output), dict(SELECTION), None, None, "", "", "", str(source), "P", DOMAIN, "",
            base_dataset_path=str(base), **options)

    with pytest.raises(CollectionTransferError):
        export(base)
    with pytest.raises(CollectionTransferError):
        export(tmp_path / "new.json", include_mod_files=True)
    result = export(tmp_path / "new.json")
    assert {path.name: path.read_bytes() for path in base.parent.iterdir()} == before
    old, new = (bundle.read_bundle_contents(path)[0] for path in (base, tmp_path / "new.json"))
    assert len(new["mods"]) == len(old["mods"]) == result["mods"] and new["package"]["id"] != old["package"]["id"]
    assert new["extensions"]["collectionModFiles"]["fileName"] == "new.mods.zip"
    assert (tmp_path / "new.mods.zip").read_bytes() == before["c.mods.zip"]


def test_exports_are_written_as_json_only(tmp_path):
    with pytest.raises(CollectionTransferError, match=r"\(\.json\)"):
        collection_transfer.export_vortex_profile_as_collection_bundle(
            {}, GAME, "id2", tmp_path / "old.mvtb", LOG, dict(SELECTION))
    assert list(tmp_path.iterdir()) == []


# --- archive installer without an archive -------------------------------------------------------

@pytest.fixture
def without_archive(tmp_path):
    """An MO2 profile with one mod of which neither the archive nor its origin is known."""
    source = _mo2(tmp_path / "source")
    (source / "mods" / "Alpha" / "meta.ini").write_text("[General]\nversion=1.0\n", "utf-8")
    transfer_gui.export_mo2_bundle(source, "P", DOMAIN, tmp_path / "p.mvtb", LOG, source / "downloads",
                                   selection=dict(SELECTION), preserve_matching_identity=True)
    return source


@pytest.mark.parametrize("planning_only", [True, False])
def test_mod_without_an_archive_is_not_copied_into_vortex(tmp_path, without_archive, planning_only):
    vortex = _Vortex(tmp_path / "vortex")
    before = dict(vortex.rows)
    with vortex.on():
        result = vortex_database.migrate_mo2_profile_to_vortex_direct_db(
            tmp_path / "p.mvtb", without_archive, vortex.user, "N", GAME, LOG, selection=dict(SELECTION),
            include_mod_files=True, archive_file_installer=True, planning_only=planning_only, db_factory=vortex.db,
            platform_name="nt", runner=lambda *_args, **_options: None)
    assert "Alpha" in [item["name"] for item in result["archivePreflightPlan"]["blockedManual"]]
    assert list(vortex.staging.iterdir()) == []
    if planning_only:
        assert vortex.rows == before and not (tmp_path / "vortex" / "backup").exists()


def test_planning_a_profile_writes_nothing(tmp_path, without_archive):
    vortex = _Vortex(tmp_path / "vortex")
    before = dict(vortex.rows)
    with vortex.on():
        result = vortex_database.migrate_mo2_profile_to_vortex_direct_db(
            tmp_path / "p.mvtb", without_archive, vortex.user, "N", GAME, LOG, selection=dict(SELECTION),
            planning_only=True, db_factory=vortex.db, platform_name="nt", runner=lambda *_args, **_options: None)
    assert result["operation"] == "vortex_profile_import_planned"
    assert vortex.rows == before and not (tmp_path / "vortex" / "backup").exists()


def test_mod_without_an_archive_is_not_copied_into_mo2(tmp_path, without_archive):
    target = _mo2(tmp_path / "target", filled=False)
    with pytest.raises(RuntimeError, match="archive_manual_resolution_required=1"):
        transfer_gui.import_bundle_to_mo2_profile(
            tmp_path / "p.mvtb", target, "N", LOG, source_mods_root=without_archive / "mods", include_mod_files=True,
            selection=dict(SELECTION), archive_file_installer=True)
    assert list((target / "mods").iterdir()) == []


# --- Profile Transfer ---------------------------------------------------------------------------

@pytest.fixture
def transfer(steps, tmp_path, monkeypatch):
    """Run the real worker of Profile Transfer for two managers; returns the answers."""
    manifest = {"source": {}, "game": {"domain": GAME}, "profiles": [{"name": "P", "mods": []}], "mods": []}
    conflicts: list[set] = []

    def export_vortex(*_args, archive_path_conflicts_out=None, **_options):
        archive_path_conflicts_out.add("same-name.7z")
        conflicts.append(archive_path_conflicts_out)
        return {}

    checked = SimpleNamespace(snapshot=SimpleNamespace(path=tmp_path, kind="test"))
    steps.record(transfer_gui, "export_mo2_bundle", "export", lambda *_args, **_options: {})
    steps.record(transfer_gui, "export_vortex_profile", "export", export_vortex)
    steps.record(transfer_gui, "import_bundle_to_mo2_profile", "mo2 profile", lambda *_args, **_options: {"status": "created"})
    steps.record(transfer_gui, "migrate_mo2_profile_to_vortex_direct_db", "vortex database",
                 lambda *_args, **options: _pending(**options))
    steps.record(transfer_gui, "migrate_mo2_profile_to_vortex", "vortex cli",
                 lambda *_args, **_options: {"operation": "direct_mo2_to_vortex", "status": "created"})
    steps.quiet(transfer_gui, "ensure_mod_managers_closed")
    steps.quiet(transfer_gui, "ensure_vortex_profile_management_enabled")
    steps.quiet(transfer_gui, "_save_fresh_vortex_state", checked)
    steps.quiet(transfer_gui, "persist_vortex_state_backups", dict.fromkeys(("bridge", "vortex_timestamped", "vortex_manual")))
    steps.quiet(transfer_gui, "_vortex_source_state_read_mode", "direct_db")
    steps.quiet(transfer_gui, "resolve_vortex_game_root")
    steps.quiet(transfer_gui, "inspect_vortex_deployment_manifest_structure", {})
    steps.quiet(vortex_direct, "_resolve_staging_folder", tmp_path)
    steps.quiet(plugin_activation, "inactive_mo2_plugins")
    steps.quiet(plugin_activation, "inactive_vortex_plugins")
    steps.quiet(transfer_gui, "_manifest_and_members", (manifest, {}))
    steps.quiet(transfer_gui, "annotate_manifest_for_root_mods", 0)
    for manager in ("MO2", "Vortex"):
        for name in ("mods", "profiles", "downloads", "state.v2"):
            (tmp_path / manager / name).mkdir(parents=True)
    (tmp_path / "MO2" / "ModOrganizer.ini").write_text("[General]\ngameName=Skyrim Special Edition\n", "utf-8")

    def run(source, target, *, method="direct_db", selection=None, **options):
        answers = Answers(True)
        dialog = SimpleNamespace(messages=answers, project_root=tmp_path, _t=lambda key, **_values: key,
                                 parent_app=SimpleNamespace(_take_deferred_scan_logs=list))
        transfer_gui.ProfileTransferDialog._transfer_worker(dialog, {
            "cancel_event": threading.Event(), "source_manager": source, "target_manager": target,
            "source_path": tmp_path / source, "target_path": tmp_path / target, "source_profile": "P",
            "source_game": GAME, "target_profile": "N", "game_domain": GAME, "vortex_game_id": GAME,
            "direct_vortex": True, "vortex_write_method": method, "downloads_dir": None,
            "transfer_selection": {**DEFAULT_SELECTION, **(selection or {})}, "order_rule_storage": "global",
            "auto_root_injector": False, "backup_before_transfer": False, **options})
        assert answers.status == "completed", answers.message
        return answers
    run.conflicts = conflicts
    return run


def test_archives_with_the_same_name_reach_mo2(transfer, steps):
    transfer("Vortex", "MO2")
    received = steps.options("mo2 profile")[0]["source_archive_conflicts"]
    assert received is transfer.conflicts[0] and received == {"same-name.7z"}


def test_mo2_to_mo2_knows_no_such_conflicts(transfer, steps):
    transfer("MO2", "MO2")
    assert steps.options("mo2 profile")[0]["source_archive_conflicts"] == set()


@pytest.mark.parametrize("matching", [True, False])
@pytest.mark.parametrize("method, step", [("direct_db", "vortex database"), ("cli_merge", "vortex cli")])
def test_fomod_matching_choice_reaches_both_write_methods(transfer, steps, method, step, matching):
    transfer("MO2", "Vortex", method=method, fomod_version_matching=matching)
    assert [name for name in steps.names() if name.startswith("vortex ")] == [step]
    assert steps.options(step)[0]["fomod_version_matching"] is matching


@pytest.mark.parametrize("fomod, mode, expected", [(True, True, True), (True, False, False), (False, True, False)])
def test_profile_transfer_writes_the_metadata_after_the_archives(transfer, steps, fomod, mode, expected):
    answers = transfer("MO2", "Vortex", selection={"fomod": fomod, "mod_files": True}, archive_file_installer=True,
                       fomod_archive_file_installer_mode=mode)
    assert [name for name in steps.names() if name in {"vortex database", "install"}] == [
        "vortex database", "install", "vortex database"]
    first, second = steps.options("vortex database")
    assert first["fomod_archive_file_installer_mode"] is expected and first["fomod_version_matching"] is True
    for key in ("include_mod_files", "archive_file_installer", "fomod_version_matching", "fomod_archive_file_installer_mode"):
        assert second[key] is False, key
    assert second["preserve_native_fomod_refs"] == ["queued"]
    assert second["post_install_matching_scope_by_ref"]["queued"] == ["new-mod"]
    report = answers.result["report"]
    assert report["fomodVersionMatching"] == {"first": True}
    assert report["postInstallModMatching"]["fomodVersionMatchingRerun"] is False


# --- start of the program -----------------------------------------------------------------------

def test_program_prepares_the_window_before_it_opens(tmp_path, monkeypatch):
    from mo2_vortex_bridge import dependency_setup, gui, worker_runtime

    order: list[str] = []
    monkeypatch.setattr(gui, "_project_root", lambda: tmp_path)
    monkeypatch.setattr(gui, "configure_localization", lambda *_args: order.append("language"))
    monkeypatch.setattr(dependency_setup, "ensure_plyvel_next_available", lambda: order.append("database") or (True, ""))
    monkeypatch.setattr(worker_runtime, "keep_ui_responsive", lambda: order.append("responsive"))
    monkeypatch.setattr(gui, "VortexTransferApp", lambda: order.append("window") or SimpleNamespace(
        mainloop=lambda: order.append("run")))
    monkeypatch.setenv("MVTB_PLYVEL_NEXT_AVAILABLE", "")
    assert gui.main() == 0
    assert order == ["language", "database", "responsive", "window", "run"]


def test_double_click_starts_the_window_without_administrator_rights(monkeypatch):
    import runpy
    import sys

    from mo2_vortex_bridge import gui, windows_elevation, windows_launcher

    for name in dir(windows_elevation):
        if name.startswith("ensure_"):
            monkeypatch.setattr(windows_elevation, name, lambda *_args, **_options: pytest.fail("no administrator rights"))
    monkeypatch.setattr(windows_launcher, "relaunch_with_pythonw_if_needed", lambda **_options: False)
    monkeypatch.setattr(gui, "main", lambda: 7)
    monkeypatch.setattr(sys, "path", list(sys.path))
    launcher = Path(__file__).resolve().parents[1] / "Mod_Manager_Toolkit.pyw"
    with pytest.raises(SystemExit) as stopped:
        runpy.run_path(str(launcher), run_name="__main__")
    assert stopped.value.code == 7


def test_names_of_older_versions_are_still_written(tmp_path, monkeypatch):
    """Settings, backups and packages of earlier versions must stay readable."""
    from mo2_vortex_bridge.companion import _manifest_base

    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert transfer_gui._user_settings_path() == tmp_path / "MO2VortexTransferBridge" / "settings.json"
    package = tmp_path / "p.mvtb"
    bundle.create_bundle(package, _manifest_base(GAME, "Skyrim", "mo2", "P", "test"), logger=LOG)
    assert bundle.read_bundle_contents(package)[0]["format"] == "mo2-vortex-transfer-bundle"
    mo2 = tmp_path / "MO2"
    for name in ("mods", "profiles/P"):
        (mo2 / name).mkdir(parents=True)
    (mo2 / "ModOrganizer.ini").write_text("[General]\ngameName=Skyrim Special Edition\n", "utf-8")
    backup_manager.create_manager_backup("MO2", mo2, tmp_path / "b.mvtbackup", LOG,
                                         include_mod_files=False, include_downloads=False)
    with zipfile.ZipFile(tmp_path / "b.mvtbackup") as archive:
        name = next(item for item in archive.namelist() if item.endswith("manifest.json"))
        assert json.loads(archive.read(name))["format"] == "mo2-vortex-transfer-backup"
