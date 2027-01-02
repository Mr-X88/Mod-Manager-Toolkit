# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
from pathlib import Path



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
