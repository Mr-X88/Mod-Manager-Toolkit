# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Every operation behind a progress bar has its own number."""
from __future__ import annotations

import logging
import queue
from pathlib import Path

import pytest

from mo2_vortex_bridge import transfer_gui
from mo2_vortex_bridge.collection_gui import _collection_progress_event
from mo2_vortex_bridge.gui import VortexTransferApp
from mo2_vortex_bridge.progress_steps import FINISH_STEPS, SeenSteps, StepNumbers
from mo2_vortex_bridge.skyrim_version_gui import SkyrimVersionManagerPanel

ENGLISH = {
    "transfer_progress_create_backup": "{phase}/{phase_total} backup",
    "transfer_progress_scan_mods": "{phase}/{phase_total} scan {current}/{total}",
    "transfer_progress_scan_fomod": "{phase}/{phase_total} fomod {current}/{total}",
    "transfer_progress_scan_conflicts": "{phase}/{phase_total} conflicts {current}/{total}",
    "transfer_progress_transfer_mods": "{phase}/{phase_total} mods {current}/{total}",
    "transfer_progress_archive_install": "{phase}/{phase_total} archives {current}/{total}",
    "transfer_progress_metadata_apply": "{phase}/{phase_total} metadata",
    "transfer_progress_transfer_data": "{phase}/{phase_total} data",
    "transfer_progress_manifest_check": "{phase}/{phase_total} manifest",
}


def test_numbers_are_consecutive_and_never_go_back():
    steps = StepNumbers(("a", "b", "c", "d"))
    assert steps.position("a") == (1, 4)
    assert steps.position("c") == (2, 3)  # "b" was not needed
    assert steps.position("a") == steps.position("unknown") == (2, 3)
    assert steps.position("d") == (3, 3)


def test_seen_steps_number_a_second_run_anew():
    steps = SeenSteps()
    assert [steps.number(step) for step in ("hash", "copy", "hash")] == [1, 2, 1]
    steps.start_run()
    assert steps.number("hash") == 3


@pytest.mark.parametrize("source, installer, manifest, expected", [
    ("MO2", False, True, ("backup", "scan", "scan_fomod", "transfer", "profile_data", "manifest")),
    ("Vortex", False, False, ("backup", "scan", "scan_fomod", "scan_conflicts", "transfer", "profile_data")),
    ("MO2", True, True, ("backup", "scan", "scan_fomod", "transfer", "archive_install", "metadata_apply",
                         "profile_data", "manifest")),
])
def test_every_transfer_operation_has_its_own_number_and_bar_segment(source, installer, manifest, expected):
    steps = transfer_gui._profile_transfer_steps(
        source_manager=source, selection={}, archive_file_installer=installer, manifest_enabled=manifest)
    assert steps == expected
    numbers, labels, last = StepNumbers(steps), [], -1
    for step in steps:
        label = transfer_gui._format_profile_transfer_progress_counter({
            "phase": step, "kind": "mods", "current": 1, "total": 2, "position": numbers.position(step),
            "backup_enabled": True, "manifest_enabled": True}, ENGLISH.get)
        labels.append(label.split()[0])
        start = transfer_gui._profile_transfer_progress_percent(0, 2, step, steps=steps)
        assert start > last
        last = transfer_gui._profile_transfer_progress_percent(2, 2, step, completed=True, steps=steps)
    assert labels == [f"{number}/{len(steps)}" for number in range(1, len(steps) + 1)]
    assert last == 99


def test_operations_that_are_switched_off_are_not_counted():
    assert transfer_gui._profile_transfer_steps(
        source_manager="Vortex", selection={"fomod": False, "mod_rules": False},
        archive_file_installer=False, manifest_enabled=False) == ("backup", "scan", "transfer", "profile_data")


def _collection(operation: str, reports: list[tuple]) -> list[str]:
    state = {"phase_index": 0, "last_percent": 0}
    return [_collection_progress_event(operation, state, current, total, "", unit)[1].split()[0]
            for current, total, unit in reports]


def test_collection_export_numbers():
    assert _collection("collection-export", [
        (0, 6, "phase"), (1, 9, "scan"), (1, 9, "fomod_archive_check"), (1, 9, "file-conflicts"),
        (1, 6, "phase"), (2, 6, "phase"), (1, 9, "mod_files"), (1, 9, "archive_create"),
        (1, 9, "archive_verify"), (5, 6, "phase"), (6, 6, "phase"),
    ]) == ["1/12", "2/12", "3/12", "4/12", "5/12", "6/12", "7/12", "8/12", "9/12", "10/10", "10/10"]


def test_collection_import_numbers():
    assert _collection("collection-import", [
        (0, 6, "phase"), (1, 9, "backup"), (1, 6, "phase"), (2, 6, "phase"), (1, 9, "archive_verify"),
        (1, 9, "archive_extract"), (4, 6, "phase"), (1, 9, "mods"), (2, 9, "mods"), (4, 6, "phase"),
        (5, 6, "phase"), (6, 6, "phase"),
    ]) == ["1/20", "2/20", "3/20", "4/20", "5/20", "6/20", "7/18", "8/17", "8/17", "9/17", "10/10", "10/10"]


class _Widget:
    def __init__(self):
        self.texts = []

    def set(self, text):
        self.texts.append(text)

    def __getattr__(self, _name):
        return lambda *_args, **_kwargs: None

    def __setitem__(self, _key, _value):
        pass


@pytest.mark.parametrize("plan, phases, expected", [
    ({}, ("revalidating", "validating", "recycling_started", "recycling_paths", "recycling", "metadata", "complete"),
     ["1/4", "2/4", "3/4", "3/4", "3/4", "4/4", "4/4"]),
    ({"vortex_game_category": True},
     ("revalidating", "validating", "vortex_deployment_purge", "deleting_game_category_started", "metadata"),
     ["1/5", "2/5", "3/5", "4/5", "5/5"]),
    ({}, ("scanning", "rendering", "preview_ready"), ["1/2", "2/2", "2/2"]),
])
def test_cleanup_numbers(plan, phases, expected):
    app = object.__new__(VortexTransferApp)
    label = _Widget()
    app.__dict__.update(cleanup_plan=plan, cleanup_progress=_Widget(), cleanup_progress_var=label,
                        _t=lambda key, **_values: key)
    for phase in phases:
        app._set_cleanup_progress(phase, 1, 2)
    assert [text.split()[0] for text in label.texts] == expected


def test_skyrim_operations_without_a_known_plan_are_numbered():
    panel = object.__new__(SkyrimVersionManagerPanel)
    panel.__dict__.update(_progress_steps=SeenSteps(), _progress_phase_position=None,
                          _t=lambda key, step: f"Step {step}")
    assert panel._step_counter("fetching", "1 / 2") == "Step 1 · 1 / 2"
    assert panel._step_counter("applying", "") == "Step 2"
    panel._progress_phase_position = (2, 5)
    assert panel._step_counter("applying", "1 / 2") == "1 / 2"


def test_mo2_scan_reports_the_fomod_archive_check_separately(tmp_path: Path):
    from mo2_vortex_bridge.transfer import export_mo2_bundle
    from test_mcp_server import make_mo2

    root = make_mo2(tmp_path / "MO2", "Main", ("Mod",))
    (root / "mods" / "Mod" / "meta.ini").write_text("[General]\ninstallationFile=mod.zip\n", encoding="utf-8")
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    reports = queue.SimpleQueue()
    export_mo2_bundle(root, "Main", "skyrimspecialedition", tmp_path / "out.mvtb", logging.getLogger("test.steps"),
                      str(downloads), selection={"fomod": True, "fomod_archive_check": True},
                      progress_callback=lambda current, total, _label, unit: reports.put((unit, current, total)))
    units = []
    while not reports.empty():
        units.append(reports.get())
    assert units[-2:] == [("fomod_archive_check", 0, 1), ("fomod_archive_check", 1, 1)]
    assert units[0][0] == "scan"


def test_a_real_transfer_shows_every_operation_with_its_own_number(tmp_path: Path, monkeypatch):
    """Run the worker of the window from Vortex to MO2 and collect the captions."""
    from test_fomod_install_check import _transfer

    seen: dict[str, set[tuple[int, int]]] = {}
    order: list[str] = []
    position = StepNumbers.position

    def record(self, step):
        result = position(self, step)
        seen.setdefault(step, set()).add(result)
        order.append(step)
        return result

    monkeypatch.setattr(StepNumbers, "position", record)
    _transfer(tmp_path, monkeypatch)
    assert list(dict.fromkeys(order)) == [
        "backup", "scan", "scan_fomod", "scan_conflicts", "transfer", "profile_data"]
    assert [seen[step] for step in dict.fromkeys(order)] == [{(number, 6)} for number in range(1, 7)]
