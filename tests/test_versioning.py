# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
import logging

from mo2_vortex_bridge.mod_matching import ModMatchingContext
from mo2_vortex_bridge.versioning import version_key, versions_equivalent, versions_compatible


def test_vortex_default_suffix_is_ignored_for_numeric_versions():
    assert version_key("6.1.0 (default)") == version_key("6.1.0")
    assert versions_equivalent("6.1.0", "6.1.0 (default)")
    assert versions_compatible("6.1.0 (default)", "6.1.0")


def test_vortex_default_suffix_is_case_and_space_insensitive():
    assert versions_equivalent("6.1.0", "6.1.0   ( DEFAULT )  ")


def test_only_trailing_default_annotation_is_ignored():
    assert versions_equivalent("6.1.0-beta", "6.1.0-beta (default)")
    assert not versions_equivalent("6.1.0 default", "6.1.0")
    assert not versions_equivalent("6.1.0 (custom)", "6.1.0")


def test_shared_mod_matching_matches_plain_version_to_vortex_default_label():
    logger = logging.getLogger("test.versioning.default-label")
    context = ModMatchingContext([["name", "version"]], logger, game_id="skyrimse")
    context.add_vortex_targets({
        "bodyslide-target": {
            "gameId": "skyrimse",
            "attributes": {
                "customFileName": "BodySlide and Outfit Studio",
                "version": "6.1.0 (default)",
            },
        },
    })

    matches = context.find_candidates_across_rows({
        "name": "BodySlide and Outfit Studio",
        "version": "6.1.0",
        "archive": {},
        "identifiers": {},
    })

    assert [key for key, _record in matches] == ["bodyslide-target"]
