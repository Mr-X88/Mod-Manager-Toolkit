# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""A native Vortex Collection made from an MO2 profile gets the MO2 order as before/after rules."""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from mo2_vortex_bridge import backup_manager, bundle, collection_transfer as ct
from test_transfer_options_take_effect import DOMAIN, GAME, LOG, SELECTION, _mo2, _package, _Vortex


@pytest.fixture
def source(tmp_path):
    return _mo2(tmp_path / "source")  # Beta has the higher priority; both contain shared.txt.


def _edit(package, change):
    manifest, extra = bundle.read_bundle_contents(package)
    change(manifest)
    ct.create_portable_collection_json(package, manifest, LOG, extra_files=extra)


def _install(vortex, *names, files=None):
    vortex.put(f"settings###mods###installPath###{GAME}", str(vortex.staging))
    for index, name in enumerate(("Alpha", "Beta", "Gamma")):
        if name not in names:
            continue
        folder = vortex.staging / f"{name} folder"
        folder.mkdir(exist_ok=True)
        for file in (files or {}).get(name, ["shared.txt", f"{name}.esp"]):
            (folder / file).write_text(name, "utf-8")
        for field, value in {
            "id": name, "type": "", "state": "installed", "installationPath": folder.name, "rules": [],
            "attributes": {"name": name, "modId": 100 + index, "fileId": 1000 + index, "version": f"1.{index}.0",
                           "fileName": f"{name}-{100 + index}.zip", "fileMD5": str(index) * 32},
        }.items():
            vortex.put(f"persistent###mods###{GAME}###{name}###{field}", value)


def _create(vortex, package, *installed, **options):
    with vortex.on(), patch.object(backup_manager, "create_manager_backup", return_value=None):
        return ct.create_vortex_collection_from_bundle(
            package, vortex.user, GAME, "basis", "List", LOG, create_backup=False, db_factory=vortex.db,
            selection={**SELECTION, "mod_files": False, "transfer_deactivated_mods": True},
            pre_resolved_mod_ids={_ref(package, name): name for name in installed}, pre_resolved_mod_ids_partial=True,
            profile_scoped_rule_storage=True, order_rule_storage="global", **options)


def _ref(package, name):
    return next(item["id"] for item in bundle.read_bundle_contents(package)[0]["mods"] if item["name"] == name)


def _rules(vortex):
    mods = vortex.state()["persistent"]["mods"][GAME]
    return {(key, rule["type"], rule["reference"]["id"]) for key, mod in mods.items() if mod.get("type") != "collection"
            for rule in mod.get("rules") or []}


def _waiting(vortex, result):
    document = json.loads((vortex.staging / result["collectionId"] / "collection.json").read_text("utf-8"))
    return [(rule["source"]["fileExpression"], rule["type"], rule["reference"]["fileExpression"])
            for rule in document["modRules"]]


def _without_saved_order(manifest):
    manifest["extensions"]["vortexCollection"].pop("mo2FileConflictOrder")


@pytest.mark.parametrize("older_package", [False, True])
def test_installed_members_get_the_mo2_order(tmp_path, source, older_package):
    package, vortex = _package(tmp_path, source, transfer_deactivated_mods=True), _Vortex(tmp_path / "vortex")
    if older_package:
        _edit(package, _without_saved_order)
    _install(vortex, "Alpha", "Beta", "Gamma")
    result = _create(vortex, package, "Alpha", "Beta", "Gamma")
    # Gamma is deactivated in MO2, so it does not decide anything.
    assert _rules(vortex) == {("Beta", "after", "Alpha")}
    assert result["loadOrderRulesApplied"] == 1
    assert _waiting(vortex, result) == []
    assert not result["profileOrderEnforcementWarning"] and not result["nativeModRulesUnresolved"]


def test_repeated_import_keeps_one_rule(tmp_path, source):
    package, vortex = _package(tmp_path, source), _Vortex(tmp_path / "vortex")
    _install(vortex, "Alpha", "Beta")
    _create(vortex, package, "Alpha", "Beta")
    _create(vortex, package, "Alpha", "Beta", overwrite_existing_collection=True)
    assert _rules(vortex) == {("Beta", "after", "Alpha")}


def test_order_waits_for_members_that_vortex_downloads_later(tmp_path, source):
    package, vortex = _package(tmp_path, source), _Vortex(tmp_path / "vortex")
    _install(vortex, "Alpha")
    result = _create(vortex, package, "Alpha")
    assert _rules(vortex) == set()
    assert _waiting(vortex, result) == [("Beta-101", "after", "Alpha-100")]
    assert not result["nativeModRulesUnresolved"]
    _install(vortex, "Beta")
    result = _create(vortex, package, "Alpha", "Beta", overwrite_existing_collection=True)
    assert _rules(vortex) == {("Beta", "after", "Alpha")}
    assert _waiting(vortex, result) == []


def test_installed_files_decide_and_not_the_package(tmp_path, source):
    package, vortex = _package(tmp_path, source), _Vortex(tmp_path / "vortex")
    _install(vortex, "Alpha", "Beta", files={"Alpha": ["a.txt"], "Beta": ["b.txt"]})
    _create(vortex, package, "Alpha", "Beta")
    assert _rules(vortex) == set()


def test_rule_of_the_user_wins(tmp_path, source):
    package, vortex = _package(tmp_path, source), _Vortex(tmp_path / "vortex")
    _install(vortex, "Alpha", "Beta")
    vortex.put(f"persistent###mods###{GAME}###Alpha###rules", [{"type": "after", "reference": {"id": "Beta"}}])
    vortex.put("persistent###profiles###basis###modState", {name: {"enabled": True} for name in ("Alpha", "Beta")})
    result = _create(vortex, package, "Alpha", "Beta")
    assert _rules(vortex) == {("Alpha", "after", "Beta")}
    assert result["loadOrderRulesCycleSkipped"] == 1


def test_vortex_package_gets_no_rules_from_its_list_position(tmp_path, source):
    package, vortex = _package(tmp_path, source), _Vortex(tmp_path / "vortex")
    _edit(package, lambda manifest: manifest["source"].update(manager="vortex"))
    _install(vortex, "Alpha", "Beta")
    _create(vortex, package, "Alpha", "Beta")
    assert _rules(vortex) == set()


def test_export_saves_the_conflicts_only_with_the_rule_option(tmp_path, source):
    def saved(**options):
        package = tmp_path / f"{len(options)}.json"
        ct.export_mo2_profile_as_collection_bundle(
            source, "P", DOMAIN, package, LOG, downloads_dir=source / "downloads", selection={**SELECTION, **options})
        names = {item["id"]: item["name"] for item in bundle.read_bundle_contents(package)[0]["mods"]}
        order = bundle.read_bundle_contents(package)[0]["extensions"]["vortexCollection"]["mo2FileConflictOrder"]
        return [(names[item["winnerRef"]], names[item["loserRef"]]) for item in order]
    assert saved() == [("Beta", "Alpha")]
    assert saved(mod_rules=False) == []
