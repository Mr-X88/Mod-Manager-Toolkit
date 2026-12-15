# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

from mo2_vortex_bridge import transfer_gui
from mo2_vortex_bridge.collection_gui import CollectionTransferPanel


def _panel():
    panel = object.__new__(CollectionTransferPanel)
    panel.app = SimpleNamespace(transfer_panel=SimpleNamespace(matching_rows=[["name", "version"]]))
    panel.matching_rows = []
    panel._render_collection_matching_rows = Mock()
    return panel


def _settings_file(monkeypatch, tmp_path, initial):
    settings_path = tmp_path / "MO2VortexTransferBridge" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps(initial), encoding="utf-8")
    monkeypatch.setattr(transfer_gui, "_user_settings_path", lambda: settings_path)
    return settings_path


def test_collections_migrates_former_shared_matching_rows_once(monkeypatch, tmp_path):
    settings_path = _settings_file(monkeypatch, tmp_path, {
        "mo2_matching_rows": [["name", "version"], ["archive_filename" ]],
        "mo2_matching_rows_migration_version": 1,
    })

    rows, migrated = transfer_gui._load_saved_collection_matching_rows_with_info()

    assert migrated is True
    assert rows == [["name", "version"], ["archive_filename"]]
    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved["collections_matching_rows"] == rows
    assert saved["collections_matching_rows_migration_version"] == 1


def test_collections_matching_rows_are_independent_after_migration(monkeypatch, tmp_path):
    settings_path = _settings_file(monkeypatch, tmp_path, {
        "mo2_matching_rows": [["name", "version"], ["archive_filename"]],
        "mo2_matching_rows_migration_version": 1,
    })

    collection_rows = transfer_gui._load_saved_collection_matching_rows()
    collection_rows = [["file_id"], ["vortex_mod_id"]]
    transfer_gui._save_collection_matching_rows(collection_rows)
    transfer_gui._save_matching_rows([["nexus_mod_id"], ["archive_filename"]])

    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved["collections_matching_rows"] == collection_rows
    assert saved["mo2_matching_rows"] == [["nexus_mod_id"], ["archive_filename"]]


def test_collection_matching_add_and_remove_rows_use_only_collection_setting(monkeypatch, tmp_path):
    settings_path = _settings_file(monkeypatch, tmp_path, {
        "mo2_matching_rows": [["nexus_mod_id"]],
        "mo2_matching_rows_migration_version": 1,
        "collections_matching_rows": [["name", "version"], ["archive_filename"]],
        "collections_matching_rows_migration_version": 1,
    })
    panel = _panel()
    panel.matching_rows = transfer_gui._load_saved_collection_matching_rows()

    panel._add_collection_matching_row()
    panel._add_collection_matching_box(0)
    panel._remove_collection_matching_box(0, 2)

    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert saved["collections_matching_rows"] == [
        ["name", "version"], ["archive_filename"], ["nexus_mod_id"]
    ]
    assert saved["mo2_matching_rows"] == [["nexus_mod_id"]]
    panel._render_collection_matching_rows.assert_called()


def test_returning_to_collections_refreshes_its_own_rows_not_profile_transfer(monkeypatch, tmp_path):
    settings_path = _settings_file(monkeypatch, tmp_path, {
        "mo2_matching_rows": [["nexus_mod_id"]],
        "mo2_matching_rows_migration_version": 1,
        "collections_matching_rows": [["file_id"], ["archive_filename"]],
        "collections_matching_rows_migration_version": 1,
    })
    panel = _panel()
    panel.matching_rows = [["name"]]
    collection_page = object()
    panel.app.collection_page = collection_page
    panel.app.main_notebook = SimpleNamespace(select=lambda: str(collection_page))

    panel._on_main_tab_changed()

    assert panel.matching_rows == [["file_id"], ["archive_filename"]]
    assert panel.app.transfer_panel.matching_rows == [["name", "version"]]
    panel._render_collection_matching_rows.assert_called_once_with()


def test_collection_import_gets_a_copy_of_its_own_saved_matching_rows(monkeypatch, tmp_path):
    _settings_file(monkeypatch, tmp_path, {
        "mo2_matching_rows": [["nexus_mod_id"]],
        "mo2_matching_rows_migration_version": 1,
        "collections_matching_rows": [["name", "version"], ["file_id"]],
        "collections_matching_rows_migration_version": 1,
    })
    panel = _panel()
    panel.matching_rows = transfer_gui._load_saved_collection_matching_rows()
    rows_for_import = [list(row) for row in panel.matching_rows]
    rows_for_import[0][0] = "vortex_mod_id"

    assert panel.matching_rows == [["name", "version"], ["file_id"]]
    assert transfer_gui._load_saved_collection_matching_rows() == panel.matching_rows
    assert transfer_gui._load_saved_matching_rows() == [["nexus_mod_id"]]
