"""MO2 profiles show the same mod counts as Vortex profiles."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mo2_vortex_bridge import collection_gui, transfer_gui
from mo2_vortex_bridge.collection_gui import CollectionTransferPanel
from mo2_vortex_bridge.transfer import inspect_mo2_instance
from test_transfer_options_take_effect import _mo2

LANGUAGES = Path(__file__).resolve().parents[1] / "languages"


def _texts(language):
    return json.loads((LANGUAGES / f"{language}.json").read_text(encoding="utf-8"))["translations"].__getitem__


class _Var:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class _Combo(dict):
    configure = dict.update


@pytest.fixture
def instance(tmp_path):
    root = _mo2(tmp_path / "MO2")  # Alpha and Beta are enabled, Gamma is disabled
    (root / "mods" / "Group_separator").mkdir()
    (root / "mods" / "New").mkdir()  # MO2 has not listed it in any profile yet
    with (root / "profiles/P/modlist.txt").open("a", encoding="utf-8") as modlist:
        modlist.write("+Group_separator\n*DLC: Dawnguard\n+Gone\n")
    off = root / "profiles" / "Off"
    off.mkdir()
    (off / "modlist.txt").write_text("-Alpha\n-Beta\n-Gamma\n-New\n", encoding="utf-8")
    (root / "profiles" / "Empty").mkdir()
    return root


EXPECTED = [
    "Empty \u2014 0 Enabled \u00b7 0 Collection \u00b7 0 Disabled \u00b7 4 Unknown \u00b7 4 Total",
    "Off \u2014 0 Enabled \u00b7 0 Collection \u00b7 4 Disabled \u00b7 0 Unknown \u00b7 4 Total",
    "P \u2014 2 Enabled \u00b7 0 Collection \u00b7 1 Disabled \u00b7 1 Unknown \u00b7 4 Total \u00b7 1 Uninstalled",
]


def test_profile_transfer_shows_the_counts_in_the_current_language(instance):
    panel = object.__new__(transfer_gui.ProfileTransferDialog)
    panel._t, panel.mo2_info = _texts("en"), inspect_mo2_instance(instance)
    panel.source_scan = {"manager": "mo2", "info": panel.mo2_info}
    panel.profile_combo, panel.source_profile_var = _Combo(), _Var()
    assert panel._populate_mo2_profiles() == panel.profile_combo["values"] == EXPECTED
    panel.source_profile_var.set(EXPECTED[2])
    panel._t = _texts("de")
    panel._translate_source_profiles()
    assert panel._profile_id() == "P" and panel.source_profile_var.get() != EXPECTED[2]


def _collections(monkeypatch, instance, profile):
    panel, shown = object.__new__(CollectionTransferPanel), []
    monkeypatch.setattr(collection_gui, "remember_mo2_instance", lambda *_args: None)
    monkeypatch.setattr(collection_gui.messagebox, "showinfo", lambda _title, text, **_options: shown.append(text))
    for name in ("target_mo2_var", "mo2_source_profile_var", "mo2_source_game_var", "mo2_downloads_var",
                 "source_status_var"):
        setattr(panel, name, _Var())
    panel.mo2_source_instance_var, panel.mo2_source_profile_combo = _Var(str(instance)), _Combo()
    panel.mo2_profile_options, panel._mo2_source_profiles, panel._t = {}, [], _texts("en")
    panel._refresh_mo2_source()
    assert panel.mo2_source_profile_combo["values"] == EXPECTED
    panel.mo2_source_profile_var.set(next(text for text in EXPECTED if text.startswith(profile)))
    return panel, shown


def test_collection_export_names_the_disabled_mods_before_it_starts(monkeypatch, instance):
    panel, shown = _collections(monkeypatch, instance, "Off")
    assert not panel._has_mods_to_export("mo2_profile", False)
    assert len(shown) == 1 and '"Off"' in shown[0] and "Disabled mods: 4" in shown[0] and "MO2" in shown[0]
    assert panel._has_mods_to_export("mo2_profile", True), "disabled mods are exported as well"
    # The user enables a mod in MO2 and exports again without a new scan.
    (instance / "profiles/Off/modlist.txt").write_text("+Alpha\n-Beta\n-Gamma\n-New\n", encoding="utf-8")
    assert panel._has_mods_to_export("mo2_profile", False) and len(shown) == 1
    assert panel.mo2_source_profile_var.get().startswith("Off \u2014 1 Enabled")


def test_collection_export_of_a_profile_without_mod_list(monkeypatch, instance):
    panel, shown = _collections(monkeypatch, instance, "Empty")
    assert not panel._has_mods_to_export("mo2_profile", True) and len(shown) == 1
    panel, shown = _collections(monkeypatch, instance, "P")
    assert panel._has_mods_to_export("mo2_profile", False) and not shown


@pytest.mark.parametrize("counts, possible", [
    ({"enabledModCount": 0, "collectionModCount": 0, "disabledModCount": 3}, False),
    ({"enabledModCount": 0, "collectionModCount": 1, "disabledModCount": 3}, True),
    (None, True),
])
def test_vortex_profile_uses_the_scanned_counts(monkeypatch, counts, possible):
    panel, shown = object.__new__(CollectionTransferPanel), []
    monkeypatch.setattr(collection_gui.messagebox, "showinfo", lambda _title, text, **_options: shown.append(text))
    panel.game_options, panel.source_game_var, panel._t = {"Skyrim": "skyrimse"}, _Var("Skyrim"), _texts("en")
    panel.profile_options, panel.source_profile_var = {"Default [a]": "a"}, _Var("Default [a]")
    panel._scanned_profile_counts_by_game = {"skyrimse": {"a": counts}} if counts else {}
    assert panel._has_mods_to_export("vortex_profile", False) is possible and bool(shown) is not possible
