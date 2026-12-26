# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Long calculations must leave the window usable and obey the Cancel button."""
from __future__ import annotations

import configparser
import inspect
import logging
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest

from mo2_vortex_bridge import fomod_reconstruction, gui, transfer, worker_runtime
from mo2_vortex_bridge.bundle import create_bundle
from mo2_vortex_bridge.companion import _manifest_base
from mo2_vortex_bridge.worker_runtime import OperationCancelled

LOGGER = logging.getLogger("test.responsiveness")


@pytest.fixture(autouse=True)
def _no_leftover_cancel_event():
    yield
    worker_runtime.set_thread_cancel_event(None)


def _large_fomod(root: Path, files: int, options: int) -> tuple[Path, Path]:
    """Independent options that change nothing visible, next to many plain files."""
    folder, archive_path = root / "mod", root / "mod.zip"
    folder.mkdir()
    plugins = "".join(
        f'<plugin name="O{i}"><files><file source="o/{i}.txt" destination="o{i % 2}.txt" priority="{i}"/></files>'
        '<typeDescriptor><type name="Optional"/></typeDescriptor></plugin>' for i in range(options))
    xml = ('<config><requiredInstallFiles><folder source="data" destination=""/></requiredInstallFiles>'
           '<installSteps><installStep name="S"><optionalFileGroups><group name="G" type="SelectAny">'
           f'<plugins>{plugins}</plugins></group></optionalFileGroups></installStep></installSteps></config>')
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("fomod/ModuleConfig.xml", xml)
        for i in range(options):
            archive.writestr(f"o/{i}.txt", b"same")
        for i in range(files):
            archive.writestr(f"data/f{i}.txt", b"x" * (i % 7))
            (folder / f"f{i}.txt").write_bytes(b"x" * (i % 7))
    for i in range(2):
        (folder / f"o{i}.txt").write_bytes(b"same")
    return folder, archive_path


def test_switch_interval_is_short_enough_and_set_before_the_window_starts():
    before = sys.getswitchinterval()
    try:
        worker_runtime.keep_ui_responsive()
        assert sys.getswitchinterval() <= 0.00051
    finally:
        sys.setswitchinterval(before)
    source = inspect.getsource(gui.main)
    assert source.index("keep_ui_responsive()") < source.index("app = VortexTransferApp()")


def test_cancel_stops_a_running_fomod_search(tmp_path):
    folder, archive_path = _large_fomod(tmp_path, files=300, options=16)
    event, outcome = threading.Event(), {}

    def work():
        worker_runtime.set_thread_cancel_event(event)
        try:
            outcome["result"] = fomod_reconstruction.reconstruct_fomod_from_installed_files(folder, archive_path, LOGGER)
        except OperationCancelled:
            outcome["cancelled"] = True

    searching = threading.Event()
    original = fomod_reconstruction._infer_fomod_by_forward_simulation

    def observed(*args, **kwargs):
        searching.set()
        return original(*args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fomod_reconstruction, "_infer_fomod_by_forward_simulation", observed)
        thread = threading.Thread(target=work, daemon=True)
        thread.start()
        assert searching.wait(20)
        time.sleep(0.1)
        event.set()
        thread.join(10)
    assert outcome == {"cancelled": True}


def test_cancel_is_not_mistaken_for_unreadable_target_data(tmp_path):
    folder, archive_path = _large_fomod(tmp_path, files=2, options=1)
    ini = configparser.ConfigParser()
    ini.read_string(f"[General]\ninstallationFile={archive_path.name}\n")
    event = threading.Event()
    event.set()
    worker_runtime.set_thread_cancel_event(event)
    with pytest.raises(OperationCancelled):
        transfer._mo2_target_fomod_for_matching(folder, ini, tmp_path, LOGGER)


def test_cancel_event_of_a_finished_operation_is_forgotten():
    event = threading.Event()
    event.set()
    worker_runtime.set_thread_cancel_event(event)
    del event
    worker_runtime.check_thread_cancelled()


def test_incomplete_source_selection_does_not_reconstruct_the_target(tmp_path, monkeypatch):
    instance = tmp_path / "MO2"
    folder = instance / "mods" / "Mod"
    folder.mkdir(parents=True)
    (instance / "profiles").mkdir()
    (folder / "meta.ini").write_text("[General]\nversion=1.0\n", encoding="utf-8")
    manifest = _manifest_base("skyrimspecialedition", "Skyrim Special Edition", "vortex", "Source", "Incomplete")
    manifest["mods"] = [{
        "id": "ref", "name": "Mod", "version": "1.0", "archive": {"fileName": "Mod.7z", "format": "7z"},
        "identifiers": {"nexusModId": 1, "nexusFileId": 2, "other": {}},
        "fomod": {"installerType": "fomod", "selectionState": "partial",
                  "selections": [{"stepName": "S", "groupName": "G"}]},
    }]
    manifest["profiles"] = [{"id": "p", "name": "Source", "manager": "vortex", "settings": {},
                             "mods": [{"modRef": "ref", "enabled": True, "priority": 0}]}]
    bundle = tmp_path / "source.mvtb"
    create_bundle(bundle, manifest, logger=LOGGER)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("the comparison is unknown without looking at the target")

    monkeypatch.setattr(transfer, "_mo2_target_fomod_for_matching", forbidden)
    result = transfer.import_bundle_to_mo2_profile(
        bundle, instance, "Imported", LOGGER, auto_root_injector=False,
        matching_rows=[["name", "version"]], fomod_version_matching=True)
    assert result["matchedMods"] == 1


def test_empty_required_install_files_do_not_crash_the_reconstruction(tmp_path):
    folder, archive_path = tmp_path / "mod", tmp_path / "mod.zip"
    folder.mkdir()
    (folder / "a.txt").write_bytes(b"a")
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("a.txt", b"a")
        archive.writestr("fomod/ModuleConfig.xml", (
            '<config><requiredInstallFiles/><installSteps><installStep name="S"><optionalFileGroups>'
            '<group name="G" type="SelectAny"><plugins><plugin name="P"><files><file source="a.txt" destination="a.txt"/>'
            '</files><typeDescriptor><type name="Optional"/></typeDescriptor></plugin></plugins></group>'
            '</optionalFileGroups></installStep></installSteps></config>'))
    result = fomod_reconstruction.reconstruct_fomod_from_installed_files(folder, archive_path, LOGGER)
    assert result["selectionState"] == "known"
    assert result["selections"][0]["selectedPlugins"] == ["P"]
