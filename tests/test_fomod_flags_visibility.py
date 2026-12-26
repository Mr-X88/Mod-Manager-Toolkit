from __future__ import annotations

import xml.etree.ElementTree as ET

from mo2_vortex_bridge.fomod_matching import (
    MATCH,
    MISMATCH,
    compare_fomod_selections,
    fomod_options_signature,
)
from mo2_vortex_bridge.fomod_reconstruction import (
    _evaluate_fomod_condition,
    _plugin_condition_flags,
)


def _record(groups):
    return {
        "installerType": "fomod",
        "selectionState": "known",
        "selections": groups,
    }


def _group(name, selected=(), *, visibility=None, group_type=None):
    result = {
        "stepName": "Base Options",
        "groupName": name,
        "selectedPlugins": list(selected),
    }
    if visibility is not None:
        result["visibility"] = visibility
    if group_type is not None:
        result["groupType"] = group_type
    return result


def test_standard_xml_condition_flag_text_is_read_without_case_folding():
    plugin = ET.fromstring(
        '<plugin name="Curvy"><conditionFlags>'
        '<flag name="BodyType">Curvy</flag>'
        '</conditionFlags></plugin>'
    )
    assert _plugin_condition_flags(plugin) == [("BodyType", "Curvy")]


def test_native_flag_identifiers_remain_case_sensitive():
    flags = {"BodyType": "Curvy", "bodytype": "Slim"}
    unknown: set[str] = set()
    upper = ET.fromstring(
        '<dependencies><flagDependency flag="BodyType" value="Curvy" /></dependencies>'
    )
    lower = ET.fromstring(
        '<dependencies><flagDependency flag="bodytype" value="Slim" /></dependencies>'
    )
    wrong_case_value = ET.fromstring(
        '<dependencies><flagDependency flag="BODYTYPE" value="Curvy" /></dependencies>'
    )
    assert _evaluate_fomod_condition(upper, flags, unknown) is True
    assert _evaluate_fomod_condition(lower, flags, unknown) is True
    assert _evaluate_fomod_condition(wrong_case_value, flags, unknown) is False


def test_legacy_flag_value_attribute_remains_supported():
    plugin = ET.fromstring(
        '<plugin name="Legacy"><conditionFlags>'
        '<flag name="LegacyFlag" value="Enabled" />'
        '</conditionFlags></plugin>'
    )
    assert _plugin_condition_flags(plugin) == [("LegacyFlag", "Enabled")]


def test_explicitly_hidden_empty_groups_may_be_absent_from_vortex_snapshot():
    visible_names = [
        "Body Shape", "Outfit Options", "Face Options", "Eyebrow Options",
        "Miscellaneous", "SKEE (RaceMenu)", "Morph Files", "Additional Options",
    ]
    saved_vortex = _record([_group(name, ["Selected"] if name != "Miscellaneous" else [])
                            for name in visible_names])
    reconstructed = _record(
        [_group(name, ["Selected"] if name != "Miscellaneous" else [],
                visibility=True, group_type="SelectAny") for name in visible_names]
        + [
            _group("Mesh", [], visibility=False, group_type="SelectAny"),
            _group("Color", [], visibility=False, group_type="SelectAny"),
        ]
    )
    assert compare_fomod_selections(saved_vortex, reconstructed) == MATCH


def test_missing_visible_group_is_not_mistaken_for_a_hidden_group():
    saved_vortex = _record([_group("Body Shape", ["Curvy"])])
    reconstructed = _record([
        _group("Body Shape", ["Curvy"], visibility=True, group_type="SelectExactlyOne"),
        _group("Outfit Options", ["Vanilla Outfits"], visibility=True, group_type="SelectAny"),
    ])
    assert compare_fomod_selections(saved_vortex, reconstructed) == MISMATCH


def test_saved_default_in_a_hidden_group_has_no_effect():
    saved_vortex = _record([_group("Mesh", ["CBBE Mesh"])])
    reconstructed = _record([_group("Mesh", [], visibility=False, group_type="SelectAny")])
    assert compare_fomod_selections(saved_vortex, reconstructed) == MATCH


def test_hidden_visibility_does_not_change_the_user_choice_signature():
    visible = _record([_group("Mesh", [], group_type="SelectAny")])
    hidden = _record([_group("Mesh", [], visibility=False, group_type="SelectAny")])
    assert fomod_options_signature(visible) == fomod_options_signature(hidden)
