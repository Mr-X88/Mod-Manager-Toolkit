# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import re
from pathlib import Path

from mo2_vortex_bridge import collection_gui
from mo2_vortex_bridge.collection_gui import CollectionTransferPanel


class _Value:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


def _panel(tmp_path: Path) -> CollectionTransferPanel:
    panel = CollectionTransferPanel.__new__(CollectionTransferPanel)
    panel.export_include_mod_files_var = _Value(True)
    panel.export_mod_files_archive_path_var = _Value("")
    panel.export_output_path_var = _Value(str(tmp_path / "My Collection.json"))
    panel.collections_directory = tmp_path / "Collections"
    panel._sync_export_mod_files_controls = lambda: None
    return panel


def test_enabling_export_mod_files_fills_archive_path_without_opening_dialog(tmp_path, monkeypatch):
    panel = _panel(tmp_path)

    def unexpected_dialog(**_kwargs):
        raise AssertionError("Enabling the checkbox must not open a file dialog")

    monkeypatch.setattr(collection_gui.filedialog, "asksaveasfilename", unexpected_dialog)

    panel._on_export_mod_files_toggled()

    assert panel.export_mod_files_archive_path_var.get() == str(tmp_path / "My Collection.mods.zip")
    assert panel.export_include_mod_files_var.get() is True


def test_enabling_export_mod_files_keeps_an_existing_archive_destination(tmp_path):
    panel = _panel(tmp_path)
    selected_archive = tmp_path / "Custom archive.zip"
    panel.export_mod_files_archive_path_var.set(str(selected_archive))

    panel._on_export_mod_files_toggled()

    assert panel.export_mod_files_archive_path_var.get() == str(selected_archive)


def test_export_archive_label_no_longer_repeats_the_zip_extension():
    root = Path(__file__).resolve().parents[1]
    for language_file in (root / "languages").glob("*.json"):
        translations = json.loads(language_file.read_text(encoding="utf-8"))["translations"]
        label = translations["collection_export_mod_files_archive"]
        if label.startswith("[[UITEXT_"):
            assert re.fullmatch(r"\[\[UITEXT_\d+_[A-Z0-9_]+\]\]", label)
        else:
            assert label.endswith((":", "：", "؟", "։"))
        assert "(.mods.zip)" not in label
        if label.startswith("[[UITEXT_"):
            continue
        # This is intentionally a multilingual label. The stable contract is
        # that it is localized text, ends in a label punctuation mark, and
        # does not redundantly repeat the archive extension.
        assert label.strip()
        assert label.endswith((":", "：", "؟", "։"))
