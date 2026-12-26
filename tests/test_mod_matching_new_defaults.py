import logging

from mo2_vortex_bridge.mod_matching import (
    DEFAULT_MATCHING_ROWS, MATCH_FIELD_LABELS, ModMatchingContext, normalize_matching_rows,
)


def test_default_matching_rows_are_the_requested_ordered_or_groups():
    expected = [["file_id", "nexus_mod_id"], ["archive_filename", "archive_file_size"], ["name", "version"]]
    assert DEFAULT_MATCHING_ROWS == expected
    assert normalize_matching_rows(None) == expected
    assert MATCH_FIELD_LABELS["file_id"] == "Nexus File ID"
    assert MATCH_FIELD_LABELS["archive_file_size"] == "Archive file size"
    assert "vortex_mod_id" not in MATCH_FIELD_LABELS


def test_legacy_vortex_key_cannot_match_a_target_by_itself():
    source = {
        "id": "source-entry",
        "name": "Source name",
        "version": "1.0",
        "archive": None,
        "identifiers": {"other": {"vortexModKey": "same-local-key"}},
        "extensions": {"vortex": {"vortexModKey": "same-local-key"}},
    }
    target = {
        "attributes": {"customFileName": "Different name", "version": "2.0"},
    }
    context = ModMatchingContext([["vortex_mod_id"]], logging.getLogger("matching-test"))
    context.add_vortex_targets({"same-local-key": target})
    assert context.rows == DEFAULT_MATCHING_ROWS
    assert context.find_candidates_across_rows(source) == []


def test_nexus_file_id_and_mod_id_are_both_required_in_first_row():
    source = {
        "id": "source-entry", "name": "Different name", "version": "9.9",
        "archive": {"fileName": "different-source.7z", "format": "7z"},
        "identifiers": {"nexusModId": 123, "nexusFileId": 456, "other": {"gameId": "skyrimse"}},
    }
    exact = {"attributes": {"customFileName": "Other", "version": "1", "modId": 123, "fileId": 456, "fileName": "other.7z"}, "gameId": "skyrimse"}
    wrong_mod = {"attributes": {"customFileName": "Other", "version": "1", "modId": 999, "fileId": 456, "fileName": "other.7z"}, "gameId": "skyrimse"}
    context = ModMatchingContext(DEFAULT_MATCHING_ROWS, logging.getLogger("matching-test"), game_id="skyrimse")
    context.add_vortex_targets({"exact": exact, "wrong-mod": wrong_mod})
    matches = context.find_candidates_across_rows(source)
    assert [key for key, _payload in matches] == ["exact"]
    assert context.last_match_filters == ["file_id", "nexus_mod_id"]


def test_archive_filename_and_exact_size_match_as_a_pair():
    context = ModMatchingContext(
        [["archive_filename", "archive_file_size"]], logging.getLogger("matching-size-test"),
        game_id="skyrimse",
    )
    context.add_target('same-size', {'kind': 'exact'}, name_aliases=['required-mod'], game_id='skyrimse', archive_file_metadata={'fileName': 'required-mod.zip', 'format': None, 'sizeBytes': 250246})
    context.add_target('six-bytes-smaller', {'kind': 'wrong'}, name_aliases=['required-mod'], game_id='skyrimse', archive_file_metadata={'fileName': 'required-mod.zip', 'format': None, 'sizeBytes': 250240})
    source = {
        "id": "source-entry", "name": "unrelated", "version": "9.9",
        "archive": {"fileName": "required-mod.zip", "sizeBytes": 250246},
        "identifiers": {"other": {"gameId": "skyrimse"}},
    }

    matches = context.find_candidates_across_rows(source)

    assert [key for key, _payload in matches] == ["same-size"]
    assert context.last_match_filters == ["archive_filename", "archive_file_size"]


def test_archive_filename_and_size_are_written_from_one_metadata_record():
    context = ModMatchingContext([['archive_filename', 'archive_file_size']])
    context.add_target('paired-archive', {'kind': 'paired'}, name_aliases=['Paired Mod'], archive_file_metadata={'fileName': 'actual-archive.zip', 'format': 'zip', 'sizeBytes': 250246})

    entry = context._targets['paired-archive']
    assert entry['archive_file_metadata'] == {
        'fileName': 'actual-archive.zip', 'format': 'zip', 'sizeBytes': 250246,
    }
    assert entry['archive_file_name'] == 'actual-archive.zip'
    assert entry['archive_file_size'] == 250246

    source = {
        'name': 'Different Mod', 'version': '2.0',
        'archive': {'fileName': 'actual-archive.zip', 'sizeBytes': 250246},
    }
    matches = context.find_candidates_across_rows(source)
    assert [key for key, _payload in matches] == ['paired-archive']
    target_fields = context.diagnostic_snapshot()['matchingReturn'][0]['matchingFields']
    assert target_fields['archive_filename']['value'] == 'actual-archive.zip'
    assert target_fields['archive_file_size']['value'] == 250246
