# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import inspect
import json
from pathlib import Path

from mo2_vortex_bridge import gui
from mo2_vortex_bridge.collection_gui import CollectionTransferPanel
from mo2_vortex_bridge.selection import SELECTION_UI_GROUPS


def test_profile_data_is_no_longer_a_visible_top_level_category():
    source = inspect.getsource(gui.VortexTransferApp._build_ui)
    language_source = inspect.getsource(gui.VortexTransferApp._apply_language)
    assert 'main_notebook.add(self.data_page' not in source
    assert 'main_notebook.tab(self.data_page' not in language_source
    assert 'self.data_page' not in source
    assert 'def _start_scan' not in inspect.getsource(gui.VortexTransferApp)


def test_collections_selection_builders_match_profile_transfer_group_layout():
    export_source = inspect.getsource(CollectionTransferPanel._build_selection_group)
    import_source = inspect.getsource(CollectionTransferPanel._build_import_selection_group)
    assert 'SELECTION_UI_GROUPS' in export_source
    assert 'SELECTION_UI_GROUPS' in import_source
    assert 'holder.pack(fill="x", anchor="w", pady=1)' in export_source
    assert 'holder.pack(fill="x", anchor="w", pady=1)' in import_source
    assert 'mod_files_group' in export_source
    assert 'mod_files_group' in import_source
    assert all(keys for _group, keys in SELECTION_UI_GROUPS)


def test_collections_matching_is_embedded_in_both_workflow_pages_not_a_separate_tab():
    build_source = inspect.getsource(CollectionTransferPanel._build)
    export_source = inspect.getsource(CollectionTransferPanel._build_export_page)
    import_source = inspect.getsource(CollectionTransferPanel._build_import_page)
    assert 'self.workflow.add(self.export_page' in build_source
    assert 'self.workflow.add(self.import_page' in build_source
    assert 'matching_page' not in build_source
    assert '_build_collection_matching_editor(self.export_page, "export")' in export_source
    assert '_build_collection_matching_editor(self.import_options, "import")' in import_source


def test_collections_matching_translations_remain_for_inline_editor_only():
    root = Path(__file__).resolve().parents[1]
    for language, expected_phrase in (
        ('en', 'independently from Profile Transfer'),
        ('de', 'unabhängig von Profile Transfer'),
    ):
        data = json.loads((root / 'languages' / f'{language}.json').read_text(encoding='utf-8'))
        translations = data['translations']
        assert 'collection_matching_group' in translations
        note = translations['collection_matching_note']
        assert expected_phrase in note or note.startswith('[[UITEXT_')
        assert 'collection_matching_tab' not in translations


def test_collection_export_only_builds_profile_data_json_without_format_selector():
    export_source = inspect.getsource(CollectionTransferPanel._build_selection_group)
    page_source = inspect.getsource(CollectionTransferPanel._build_export_page)
    worker_source = inspect.getsource(CollectionTransferPanel._start_export_worker)
    assert 'collection_export_include_mod_files' not in page_source
    assert export_source.count('collection_export_include_mod_files') == 1
    assert 'format_group' not in export_source
    assert 'collection_export_format' not in export_source
    assert 'mod_files_group.grid(row=1, column=0, columnspan=2' in export_source
    assert 'export_mod_files_archive_entry' in export_source
    assert export_source.index('"collection_export_output_path"') < export_source.index('"collection_export_mod_files_archive"')
    assert 'expected_suffix = ".json"' in worker_source
    assert 'export_format' not in worker_source
    assert 'collection_export_output_path' not in page_source


def test_collection_export_api_requires_current_json_and_import_rejects_old_mvtb():
    from mo2_vortex_bridge import collection_transfer
    export_source = inspect.getsource(collection_transfer.export_vortex_profile_as_collection_bundle)
    guard_source = inspect.getsource(collection_transfer._profile_data_json_output_path)
    assert '_profile_data_json_output_path(output)' in export_source
    assert 'path.suffix.casefold() != ".json"' in guard_source
    import_source = inspect.getsource(CollectionTransferPanel._start_import_worker)
    assert '{".json", ".zip", ".7z"}' in import_source
    assert '.mvtb' not in import_source


def test_collection_import_picker_explicitly_supports_readable_profile_data_json():
    browse_source = inspect.getsource(CollectionTransferPanel._browse_import_bundle)
    refresh_source = inspect.getsource(CollectionTransferPanel._refresh_import_bundle_choices)
    import_source = inspect.getsource(CollectionTransferPanel._import_bundle_worker)
    start_source = inspect.getsource(CollectionTransferPanel._start_import_worker)
    assert '("Profile Data JSON", "*.json")' in browse_source
    assert 'self.collections_directory.glob("*.json") if is_mvtb_json_container(path)' in refresh_source
    assert 'is_mvtb_json_container(source)' in import_source
    assert '.mvtb' not in start_source
    assert '{".json", ".zip", ".7z"}' in start_source


def test_default_state_annotations_are_removed_from_all_language_checkbox_labels():
    root = Path(__file__).resolve().parents[1]
    import re
    patterns = (
        re.compile(r"\((?:disabled|enabled) by default\)", re.I),
        re.compile(r"\(standardmäßig\s+(?:deaktiviert|aktiviert|aus|an)\)", re.I),
    )
    for path in (root / 'languages').glob('*.json'):
        data = json.loads(path.read_text(encoding='utf-8'))
        values = data.get('translations', {}).values()
        for value in values:
            if isinstance(value, str):
                assert not any(pattern.search(value) for pattern in patterns), f'{path.name}: {value}'
        translations = data['translations']
        for key in (
            'collection_export_output_path', 'collection_export_mod_files_archive',
            'collection_import_bundle', 'collection_import_note', 'collection_profile_data_json_required',
            'collection_choose_profile_data_json', 'collection_export_output_path',
        ):
            assert key in translations, f'{path.name}: missing {key}'


def test_profile_transfer_renders_only_one_mod_matching_group_frame():
    from mo2_vortex_bridge.transfer_gui import ProfileTransferDialog
    source = inspect.getsource(ProfileTransferDialog._build)
    assert source.count('text=self._t("transfer_matching_group")') == 1
    assert 'transfer_mod_matching_group' not in source
