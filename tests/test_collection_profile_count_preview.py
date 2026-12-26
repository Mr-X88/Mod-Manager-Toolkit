# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mo2_vortex_bridge.collection_gui import CollectionTransferPanel
from mo2_vortex_bridge.profile_summary import format_source_profile_counts
from mo2_vortex_bridge.vortex_files import summarize_vortex_state


def _state():
    return {
        "persistent": {
            "mods": {
                "skyrimse": {
                    "enabled-mod": {},
                    "vortex_collection_recommendation": {},
                    "disabled-mod": {},
                    "unknown-mod": {},
                },
            },
            "profiles": {
                "profile-1": {
                    "name": "Test Profile",
                    "gameId": "skyrimse",
                    "modState": {
                        "enabled-mod": {"enabled": True},
                        "vortex_collection_recommendation": {"enabled": True},
                        "disabled-mod": {"enabled": False},
                    },
                },
            },
        },
        "settings": {
            "gameMode": {"current": "skyrimse"},
            "profiles": {"activeProfileId": "profile-1"},
        },
    }


def _translate(key: str, **values):
    templates = {
        "source_profile_mod_counts": (
            "{enabled} Enabled · {collections} Collection · {disabled} Disabled · "
            "{unknown} Unknown · {total} Total"
        ),
        "source_uninstalled_count": "{count} Uninstalled",
    }
    return templates[key]


class _Var:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class _Combo:
    def __init__(self):
        self.values = []

    def configure(self, **kwargs):
        if "values" in kwargs:
            self.values = list(kwargs["values"])


def test_shared_vortex_summary_can_run_without_a_disk_snapshot():
    summary = summarize_vortex_state(_state())
    assert summary["sourceKind"] == "in-memory"
    assert summary["profiles"][0]["enabledModCount"] == 1
    assert summary["profiles"][0]["collectionModCount"] == 1
    assert summary["profiles"][0]["disabledModCount"] == 1
    assert summary["profiles"][0]["unknownModCount"] == 1
    assert summary["profiles"][0]["totalModCount"] == 4


def test_collection_scan_carries_the_same_vortex_profile_counters():
    panel = object.__new__(CollectionTransferPanel)
    state = _state()
    profiles = {"profile-1": state["persistent"]["profiles"]["profile-1"]}
    context = SimpleNamespace(logger=logging.getLogger("test.collection-profile-counts"))
    with patch("mo2_vortex_bridge.collection_gui.load_collection_state", return_value=(state, Path("/vortex"), "direct-leveldb")), \
         patch("mo2_vortex_bridge.collection_gui.list_vortex_collections", return_value=[]), \
         patch("mo2_vortex_bridge.collection_gui._find_game_profiles", return_value=profiles):
        result = panel._scan_worker(context, "/vortex", "direct_db")

    row = result["profileCountsByGame"]["skyrimse"]["profile-1"]
    assert [row[key] for key in (
        "enabledModCount", "collectionModCount", "disabledModCount", "unknownModCount", "totalModCount"
    )] == [1, 1, 1, 1, 4]


def test_collection_vortex_profile_option_shows_same_count_line_as_profile_transfer():
    panel = object.__new__(CollectionTransferPanel)
    state = _state()
    summary_row = summarize_vortex_state(state)["profiles"][0]
    panel.source_state = state
    panel.game_options = {"Skyrim Special Edition [skyrimse]": "skyrimse"}
    panel.source_game_var = _Var("Skyrim Special Edition [skyrimse]")
    panel._scanned_profiles_by_game = {
        "skyrimse": {"profile-1": state["persistent"]["profiles"]["profile-1"]},
    }
    panel._scanned_profile_counts_by_game = {"skyrimse": {"profile-1": summary_row}}
    panel._scanned_collections_by_game = {"skyrimse": []}
    panel.source_profile_var = _Var("")
    panel.source_collection_var = _Var("")
    panel.source_profile_combo = _Combo()
    panel.source_collection_combo = _Combo()
    panel._t = _translate

    CollectionTransferPanel._refresh_vortex_source_choices(panel)

    assert len(panel.source_profile_combo.values) == 1
    label = panel.source_profile_combo.values[0]
    assert "Test Profile [profile-1]" in label
    assert "1 Enabled · 1 Collection · 1 Disabled · 1 Unknown · 4 Total" in label
    assert panel.source_profile_var.get() == label


def test_shared_count_formatter_adds_uninstalled_only_when_present():
    formatted = format_source_profile_counts({
        "enabledModCount": 4,
        "collectionModCount": 0,
        "disabledModCount": 0,
        "unknownModCount": 0,
        "uninstalledModCount": 2,
        "totalModCount": 6,
    }, _translate)
    assert formatted.endswith(" · 2 Uninstalled")
