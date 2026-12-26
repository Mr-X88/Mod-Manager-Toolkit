# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Profile Transfer lets the user pick a Vortex instance as source."""
from __future__ import annotations

from pathlib import Path
import time
import tkinter as tk
from types import SimpleNamespace

import pytest

from mo2_vortex_bridge import transfer_gui
from mo2_vortex_bridge.transfer_gui import ProfileTransferDialog


@pytest.fixture(scope="module")
def tk_root():
    for _attempt in range(5):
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
    first = tmp_path / "Roaming" / "Vortex"
    executable = tmp_path / "Vortex" / "Vortex" / "Vortex.exe"
    second = tmp_path / "Vortex" / "Vortex Data" / "Instance2"
    for folder in (first, second, executable.parent):
        folder.mkdir(parents=True)
    executable.write_bytes(b"not executed")
    monkeypatch.setenv("APPDATA", str(first.parent))
    monkeypatch.setattr(transfer_gui, "discover_vortex_executable", lambda *_args: executable)
    monkeypatch.setattr(transfer_gui, "detect_mo2_instance", lambda *_args: None)
    monkeypatch.setattr(transfer_gui, "prepare_vortex_instance", lambda *_a, **_k: pytest.fail("source was changed"))
    warnings, remembered = [], []
    monkeypatch.setattr(transfer_gui.messagebox, "showwarning", lambda *args, **_kwargs: warnings.append(args))
    app = SimpleNamespace(
        _t=lambda key, **_values: key, project_root=tmp_path, language_code="en", languages={},
        user_data_var=tk.StringVar(tk_root, value=str(first)), transfer_page=tk_root, main_notebook=None,
        _remember_vortex_user_data=lambda path, origin: remembered.append((Path(path), origin)),
    )
    created = ProfileTransferDialog(app)
    created.first, created.second, created.warnings, created.remembered = first, second, warnings, remembered
    yield created
    created.destroy()


def _direction(panel, code: str) -> None:
    panel.direction_var.set(panel._t(panel.DIRECTION_KEYS[code][2]))
    panel._on_direction_changed()


def _select(panel, number: int) -> None:
    panel.source_vortex_instance_var.set(str(number))
    panel._on_source_vortex_instance_selected()


def test_selector_is_shown_only_for_a_vortex_source(panel) -> None:
    assert list(panel.source_vortex_instance_combo["values"]) == [str(number) for number in range(1, 11)]
    for code, (source, _target, _label) in panel.DIRECTION_KEYS.items():
        _direction(panel, code)
        for widget in (panel.source_vortex_instance_label, panel.source_vortex_instance_combo):
            assert bool(widget.winfo_manager()) is (source == "Vortex"), code


def test_selecting_an_instance_sets_only_the_source(panel) -> None:
    _direction(panel, "vortex_to_vortex")
    assert panel.source_vortex_instance_var.get() == "1"
    target = panel.target_path_var.get()
    panel.source_profiles["Old"] = "old"
    panel.source_profile_var.set("Old")
    _select(panel, 2)
    assert Path(panel.source_path_var.get()) == panel.second
    assert panel.remembered == [(panel.second, "transfer_source")]
    assert not panel.source_profiles and panel.source_profile_var.get() == ""
    assert (panel.target_path_var.get(), panel.vortex_instance_var.get()) == (target, "1")
    _direction(panel, "mo2_to_vortex")
    _direction(panel, "vortex_to_mo2")
    assert panel.source_vortex_instance_var.get() == "2", "the choice is kept"
    _select(panel, 1)
    assert Path(panel.source_path_var.get()) == panel.first and not panel.warnings


def test_a_missing_instance_keeps_the_source(panel) -> None:
    _direction(panel, "vortex_to_mo2")
    _select(panel, 5)
    assert Path(panel.source_path_var.get()) == panel.first
    assert panel.source_vortex_instance_var.get() == "1" and len(panel.warnings) == 1
    assert not (panel.second.parent / "Instance5").exists()


def test_the_selector_follows_the_folder_field(panel, tmp_path) -> None:
    _direction(panel, "vortex_to_mo2")
    for folder, shown in ((panel.second, "2"), (tmp_path / "Copy of Vortex", ""), (panel.first, "1"), ("", "")):
        panel.source_path_var.set(str(folder))
        assert panel.source_vortex_instance_var.get() == shown