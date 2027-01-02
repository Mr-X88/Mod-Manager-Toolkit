# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Vortex to MO2: the separators of the requirement levels stand in ascending order."""
from __future__ import annotations

from mo2_vortex_bridge.mod_order import _order_and_split_separator_runs


def _order(rules, *runs):
    """Each run is (level, rule block, mods); each rule is (earlier mod, later mod)."""
    adjacency = {mod: set() for _level, _block, mods in runs for mod in mods}
    for earlier, later in rules:
        adjacency[earlier].add(later)
    ordered, _details = _order_and_split_separator_runs(
        [{"level": level, "rule_block": block, "refs": list(mods)} for level, block, mods in runs], adjacency)
    position = {mod: index for index, mod in enumerate(mod for run in ordered for mod in run["refs"])}
    assert sorted(position) == sorted(adjacency)
    assert all(position[earlier] < position[later] for earlier, later in rules)
    return [(run["level"], run["rule_block"]) for run in ordered]


def test_level_without_remaining_requirement_stays_behind_the_lower_levels():
    # "creatures" needs "critters", but a rule of Vortex puts "critters" after "creatures".
    # Level 1 has to wait for a mod without requirements, so level 4 was free first.
    assert _order(
        [("papyrus", "framework"), ("framework", "physics"), ("physics", "critters"), ("creatures", "critters")],
        (1, None, ["framework"]), (2, None, ["physics"]), (4, None, ["creatures"]), (4, 1, ["critters"]),
        (None, None, ["papyrus"]),
    ) == [(None, None), (1, None), (2, None), (4, None), (4, 1)]


def test_a_rule_can_still_put_a_higher_level_first():
    assert _order([("high", "low")], (1, None, ["base"]), (2, None, ["low"]), (3, None, ["high"]), (None, None, ["rest"])) \
        == [(1, None), (3, None), (2, None), (None, None)]


def test_mods_without_requirements_stay_last_if_no_rule_moves_them():
    assert _order([("a", "b")], (1, None, ["a"]), (2, None, ["b"]), (None, None, ["rest"])) \
        == [(1, None), (2, None), (None, None)]
