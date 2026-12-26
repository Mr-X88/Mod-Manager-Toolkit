from copy import deepcopy

from mo2_vortex_bridge.fomod_matching import (
    MATCH, MISMATCH, UNKNOWN, compare_fomod_selections,
    fomod_option_signatures, fomod_options_signature, fomod_signature,
    normalize_fomod_for_comparison, preserve_raw_fomod,
)


def _fomod(*, state="known", selected=("High Resolution",), files=None):
    result = {
        "installerType": "fomod",
        "selectionState": state,
        "selections": [{
            "stepName": "Main Install",
            "groupName": "Textures",
            "groupType": "SelectExactlyOne",
            "selectedPlugins": list(selected),
            "extensions": {"vortex": {"choiceIndices": [2]}},
        }],
        "rawVortexChoices": {"opaque": [1, 2, 3]},
    }
    if files is not None:
        result["resolvedFiles"] = files
    return result


def test_normalization_is_comparison_only_and_does_not_mutate_raw_payload():
    raw = _fomod(selected=("  High   Resolution ", "Optional Patch"))
    before = deepcopy(raw)
    normalized = normalize_fomod_for_comparison(raw)
    assert normalized["groups"][0]["selected"] == ["high resolution", "optional patch"]
    assert raw == before
    assert preserve_raw_fomod(raw) == before
    assert normalized != raw


def test_vortex_and_mo2_equivalent_selection_payloads_match():
    vortex = _fomod(selected=("High Resolution", "Optional Patch"))
    mo2 = {
        "installerType": "fomod",
        "selectionState": "known",
        "selections": [{
            "stepName": "main install", "groupName": "textures",
            "groupType": "selectexactlyone",
            "selectedPlugins": ["Optional Patch", "high resolution"],
        }],
    }
    assert compare_fomod_selections(vortex, mo2) == MATCH


def test_different_choices_or_resolved_files_are_mismatches():
    assert compare_fomod_selections(_fomod(selected=("A",)), _fomod(selected=("B",))) == MISMATCH
    assert compare_fomod_selections(_fomod(files=["a.esp"]), _fomod(files=["b.esp"])) == MISMATCH


def test_missing_or_partial_legacy_data_is_unknown_not_mismatch():
    assert compare_fomod_selections(_fomod(), None) == UNKNOWN
    assert compare_fomod_selections(_fomod(), _fomod(state="partial")) == UNKNOWN


def test_missing_resulting_file_list_on_one_side_does_not_break_choice_match():
    assert compare_fomod_selections(_fomod(files=["a.esp"]), _fomod()) == MATCH


def test_deselected_options_are_compared_when_both_sources_record_them():
    left = _fomod()
    right = _fomod()
    left["selections"][0]["deselectedPlugins"] = ["4K"]
    right["selections"][0]["deselectedPlugins"] = ["8K"]
    assert compare_fomod_selections(left, right) == MISMATCH


def test_missing_deselected_field_is_not_interpreted_as_empty():
    left = _fomod()
    right = _fomod()
    left["selections"][0]["deselectedPlugins"] = ["4K"]
    assert compare_fomod_selections(left, right) == MATCH


def test_missing_selected_field_is_unknown_not_an_empty_choice():
    record = _fomod()
    record["selections"][0].pop("selectedPlugins")
    assert normalize_fomod_for_comparison(record) is None
    assert compare_fomod_selections(record, _fomod()) == UNKNOWN


def test_module_config_hash_is_part_of_fomod_version_comparison():
    left = _fomod()
    right = _fomod()
    left["moduleConfigSha256"] = "a" * 64
    left["moduleConfigIdentityState"] = "verified"
    right["moduleConfigSha256"] = "a" * 64
    right["moduleConfigIdentityState"] = "verified"
    assert compare_fomod_selections(left, right) == MATCH

    right["moduleConfigSha256"] = "b" * 64
    assert compare_fomod_selections(left, right) == MISMATCH
    right.pop("moduleConfigSha256")
    assert compare_fomod_selections(left, right) == UNKNOWN


def test_invalid_module_config_hash_never_becomes_a_match():
    left = _fomod()
    right = _fomod()
    left["moduleConfigSha256"] = "not-a-sha256"
    assert normalize_fomod_for_comparison(left) is None
    assert compare_fomod_selections(left, right) == UNKNOWN


def test_full_options_and_per_group_signatures_are_stable_and_distinct():
    left = _fomod(selected=("High Resolution", "Patch"))
    right = _fomod(selected=("High Resolution", "Patch"))
    left["moduleConfigSha256"] = "a" * 64
    left["moduleConfigIdentityState"] = "verified"
    right["moduleConfigSha256"] = "b" * 64
    right["moduleConfigIdentityState"] = "verified"
    assert fomod_options_signature(left) == fomod_options_signature(right)
    assert len(fomod_options_signature(left)) == 64
    group_signatures = fomod_option_signatures(left)
    assert len(group_signatures) == 1
    assert len(group_signatures[0]["signature"]) == 64
    assert fomod_signature(left) != fomod_signature(right)
    right["selections"][0]["selectedPlugins"] = ["Low Resolution"]
    assert fomod_options_signature(left) != fomod_options_signature(right)


def test_module_config_digest_is_not_trusted_without_verified_archive_provenance():
    left = _fomod()
    right = _fomod()
    left["moduleConfigSha256"] = "a" * 64
    # The digest exists, but it was not proven to come from one unique archive member.
    assert normalize_fomod_for_comparison(left) is None
    assert compare_fomod_selections(left, right) == UNKNOWN
    left["moduleConfigIdentityState"] = "verified"
    assert compare_fomod_selections(left, right) == UNKNOWN


def test_options_signature_is_available_without_module_config_identity():
    left = _fomod(selected=("High Resolution", "Patch"))
    right = _fomod(selected=("High Resolution", "Patch"))
    left["moduleConfigSha256"] = "a" * 64
    left["moduleConfigIdentityState"] = "verified"
    right["moduleConfigSha256"] = "b" * 64
    right["moduleConfigIdentityState"] = "verified"
    assert fomod_options_signature(left) == fomod_options_signature(right)
    assert fomod_option_signatures(left) == fomod_option_signatures(right)
