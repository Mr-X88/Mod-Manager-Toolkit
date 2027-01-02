"""Mods keep their Nexus category on the way between Vortex and MO2."""
import json
import logging

import pytest

from mo2_vortex_bridge.bundle import read_bundle_contents
from mo2_vortex_bridge.mo2_categories import Mo2CategoryStore, nexus_category_id
from mo2_vortex_bridge.vortex_direct import _add_nexus_categories, _ensure_vortex_category_path
from test_transfer_options_take_effect import (
    DOMAIN, GAME, LOG, _collection_import, _mo2, _package, _profile_transfer, _Vortex,
)

NEXUS = {"20": "Skyrim Special Edition", "26": "Body, Face, and Hair", "39": "Utilities", "51": "Animation"}


def _source(root, ids=(("Alpha", ["26"]), ("Beta", ["51", "1704"]))):
    """A profile whose mods came from a Vortex without category names."""
    source = _mo2(root)
    (source / "categories.dat").write_text("".join(
        f"{index}|{name}|0\n" for index, name in enumerate(NEXUS.values(), 1)), "utf-8")
    (source / "nexuscatmap.dat").write_text("".join(
        f"{index}|{name}|{key}\n" for index, (key, name) in enumerate(NEXUS.items(), 1)), "utf-8")
    for name, values in ids:
        text = json.dumps(json.dumps(values))
        with (source / "mods" / name / "meta.ini").open("a", encoding="utf-8") as stream:
            stream.write(f"\n[Bridge Metadata]\nvortexSourceCategoryIdsJson={text}\nvortexUnresolvedCategoryIdsJson={text}\n")
    return source


def _shown(state):
    """Return the category names as Vortex shows them: it uses the first number only."""
    catalog = state["persistent"].get("categories", {}).get(GAME, {})
    mods = state["persistent"]["mods"][GAME].values()
    return {mod["attributes"]["modName"]: catalog.get(str(mod["attributes"].get("category")).split(",")[0], {}).get("name")
            for mod in mods}


@pytest.mark.parametrize("route", ["profile_transfer", "collection"])
def test_vortex_shows_the_category_names(tmp_path, route):
    source = _source(tmp_path / "source")
    vortex = (_profile_transfer(tmp_path, source) if route == "profile_transfer"
              else _collection_import(tmp_path, _package(tmp_path, source)))
    shown = _shown(vortex.state())
    assert (shown["Alpha"], shown["Beta"]) == ("Body, Face, and Hair", "Animation")
    catalog = vortex.state()["persistent"]["categories"][GAME]
    assert {key: value["name"] for key, value in catalog.items()} == NEXUS, "the complete list, for later downloads"


def test_unused_own_categories_give_way_to_the_list(tmp_path, monkeypatch):
    source = _source(tmp_path / "source")
    original = _Vortex.__init__

    def prepared(self, root):
        original(self, root)
        for key, name, parent in (("mvtb_1", "Utilities", None), ("mvtb_10", "Animation", None), ("mvtb_2", "My own", None),
                                  ("mvtb_3", "Skyrim Special Edition", None), ("mvtb_4", "Mine", "mvtb_3")):
            self.put(f"persistent###categories###{GAME}###{key}###name", name)
            self.put(f"persistent###categories###{GAME}###{key}###order", 0)
            if parent:
                self.put(f"persistent###categories###{GAME}###{key}###parentCategory", parent)
        self.put(f"persistent###mods###{GAME}###other###attributes###category", "mvtb_10")
        self.put(f"persistent###mods###{GAME}###other###attributes###modName", "Other")

    monkeypatch.setattr(_Vortex, "__init__", prepared)
    state = _profile_transfer(tmp_path, source).state()
    own = {key for key in state["persistent"]["categories"][GAME] if key.startswith("mvtb_")}
    assert own == {"mvtb_10", "mvtb_2", "mvtb_3", "mvtb_4"}, "used ones, other names and their parents stay"
    shown = _shown(state)
    assert (shown["Other"], shown["Alpha"], shown["Beta"]) == ("Animation", "Body, Face, and Hair", "Animation")


def test_the_list_which_vortex_loaded_is_used_unchanged():
    catalog = {"20": {"name": "Skyrim Special Edition", "order": 0},
               "26": {"name": "Body, Face, and Hair", "order": 1, "parentCategory": "20"}}
    before, created = json.loads(json.dumps(catalog)), {}
    record = {"categories": [{"id": "5", "name": "Body, Face, and Hair", "source": "mo2", "path": [
        {"id": "5", "name": "Body, Face, and Hair", "nexusIds": [26]}]}],
        "extensions": {"vortex": {"sourceCategoryIds": ["26"]}}}
    manifest = {"extensions": {"nexusCategories": NEXUS}}
    assert _add_nexus_categories(manifest, [record], catalog, created, {}, LOG) == []
    assert _ensure_vortex_category_path(record["categories"][0], catalog, created, LOG, nexus_id=nexus_category_id(record)) == "26"
    assert (catalog, created) == (before, {})


@pytest.mark.parametrize("record, expected", [
    ({"categories": [{"id": "51,1704", "source": "vortex"}]}, "51"), ({"categories": [{"id": 26, "source": "vortex"}]}, "26"),
    ({"categories": [{"id": "5", "source": "mo2"}]}, ""), ({"extensions": {"vortex": {"sourceCategoryIds": ["mvtb_3"]}}}, ""),
    ({"extensions": {"vortex": {"unresolvedCategoryIds": ["39"]}}}, "39"), ({}, "")])
def test_only_vortex_numbers_are_nexus_numbers(record, expected):
    assert nexus_category_id(record) == expected


@pytest.mark.parametrize("line, expected", [
    ('category="3,"', "Utilities"), ('category="3,4"', "Utilities"), ("category=3", "Utilities"),
    ('category="-1,"\nnexusCategory=51', "Body, Face, and Hair"), ("category=0", "Body, Face, and Hair")])
def test_a_category_chosen_in_mo2_has_priority(tmp_path, line, expected):
    source = _source(tmp_path / "source", ids=(("Alpha", ["26"]),))
    meta = source / "mods" / "Alpha" / "meta.ini"
    meta.write_text(meta.read_text("utf-8").replace("[General]\n", f"[General]\n{line}\n", 1), "utf-8")
    meta = source / "mods" / "Beta" / "meta.ini"
    meta.write_text(meta.read_text("utf-8").replace("[General]\n", "[General]\nnexusCategory=51\n", 1), "utf-8")
    manifest, _members = read_bundle_contents(_package(tmp_path, source))
    categories = {mod["name"]: mod["categories"] for mod in manifest["mods"]}
    assert categories["Alpha"][0]["name"] == expected
    assert categories["Beta"][0]["name"] == "Animation"


def test_mo2_finds_its_category_for_a_nexus_number(tmp_path):
    source = _source(tmp_path / "source")
    store = Mo2CategoryStore.open(source, source / "mods", LOG)
    assert (store.id_for_nexus("51"), store.id_for_nexus("1704"), store.id_for_nexus("")) == (4, None, None)
