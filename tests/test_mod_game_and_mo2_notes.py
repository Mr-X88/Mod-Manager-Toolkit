"""A mod keeps its own Nexus game, and MO2 keeps what the user noted about a mod."""
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

import ast
import configparser
import importlib
import json
import logging
import zipfile
from pathlib import Path

import pytest

import test_progress_after_last_mod as profile_run
from test_mcp_server import GAME, make_mo2

import mo2_vortex_bridge
from mo2_vortex_bridge import vortex_direct
from mo2_vortex_bridge.archive_preflight import build_archive_preflight_plan
from mo2_vortex_bridge.companion import EXPORT_FORMAT, export_mo2, vortex_export_to_manifest
from mo2_vortex_bridge.export_sanitization import sanitize_portable_collection_export
from mo2_vortex_bridge.game_identity import mod_nexus_domain, record_nexus_domain, vortex_mod_nexus_domain
from mo2_vortex_bridge.selection import DEFAULT_SELECTION
from mo2_vortex_bridge.transfer import import_bundle_to_mo2_profile
from mo2_vortex_bridge.vortex_collection_archive import member_domain

DOMAIN = "skyrimspecialedition"
LOGGER = logging.getLogger("test.mod_game")
SOURCES = sorted(Path(mo2_vortex_bridge.__file__).parent.glob("*.py"))
NOTES = {"notes": "needs a patch", "comments": "my favourite", "color": "@Variant(\\0\\0\\0\\x43)", "endorsed": "1",
         "tracked": "1", "ignoredVersion": "8.0", "newestVersion": "9.0", "nexusCategory": "30"}


@pytest.mark.parametrize("path", SOURCES, ids=lambda path: path.stem)
def test_names_imported_inside_a_function_exist(path: Path):
    """The import of a Collection with mod files stopped because one of them did not."""
    missing = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            package = f"mo2_vortex_bridge.{node.module}" if node.module else "mo2_vortex_bridge"
            module = importlib.import_module(package)
            for name in (alias.name for alias in node.names):
                if not hasattr(module, name):
                    try:
                        importlib.import_module(f"{package}.{name}")
                    except ImportError:
                        missing.append(f"line {node.lineno}: {node.module}.{name}")
    assert missing == []


@pytest.mark.parametrize("profile, values, expected", [
    ("skyrimse", ["Skyrim"], "skyrim"), (DOMAIN, ["SkyrimSE"], None), ("skyrimse", ["skyrimvr"], None),
    ("skyrimse", ["site"], "site"), ("skyrimse", ["something new", None, ""], None),
    ("falloutnv", ["Fallout3"], "fallout3"), ("skyrimse", [None, "skyrim", "skyrimse"], "skyrim"),
    ("enderal", ["EnderalSE"], "enderalspecialedition"),
])
def test_only_another_known_game_is_reported(profile, values, expected):
    assert mod_nexus_domain(profile, *values) == expected


def test_vortex_data_of_another_mod_id_does_not_decide():
    download = {"modInfo": {"nexus": {"ids": {"gameId": "skyrim", "modId": 7}},
                            "meta": {"domainName": "skyrim", "details": {"modId": "7"}}}}
    assert vortex_mod_nexus_domain("skyrimse", 7, {}, download) == "skyrim"
    assert vortex_mod_nexus_domain("skyrimse", 8, {"downloadGame": "skyrimse"}, download) is None
    assert vortex_mod_nexus_domain("skyrimse", None, {"downloadGame": "skyrim"}, download) is None


def _source(root: Path) -> Path:
    """Two mods: one of Skyrim Special Edition and one of Skyrim with notes."""
    make_mo2(root, "Src")
    meta = root / "mods" / "Patch Mod" / "meta.ini"
    extra = "".join(f"{key}={value}\n" for key, value in {"gameName": "Skyrim", **NOTES}.items())
    meta.write_text(meta.read_text(encoding="utf-8").replace("[General]\n", "[General]\n" + extra), encoding="utf-8")
    for index, name in enumerate(("Core Mod", "Patch Mod")):
        with zipfile.ZipFile(root / "downloads" / f"{name}-{100 + index}.7z", "w") as archive:
            archive.writestr("shared.txt", name)
    return root


def _meta(mod: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(mod / "meta.ini", encoding="utf-8")
    return parser


def _to_mo2(tmp_path: Path, selection: dict, prepare=None) -> Path:
    source = _source(tmp_path / "source")
    bundle = tmp_path / "profile.mvtb"
    selection = {**DEFAULT_SELECTION, "mod_files": True, "dependencies": False, **selection}
    export_mo2(source / "mods", source / "profiles" / "Src", DOMAIN, "Src", source / "downloads", bundle, LOGGER,
               selection=selection)
    target = make_mo2(tmp_path / "target", "Default", mods=())
    if prepare:
        prepare(target)
    import_bundle_to_mo2_profile(bundle, target, "New", LOGGER, include_mod_files=True,
                                 source_mods_root=source / "mods", selection=selection)
    return target / "mods"


def test_mo2_to_mo2_keeps_game_notes_and_installed_files(tmp_path: Path):
    mods = _to_mo2(tmp_path, {})
    patch_mod, core_mod = _meta(mods / "Patch Mod"), _meta(mods / "Core Mod")
    assert {key: patch_mod["General"].get(key) for key in NOTES} == NOTES
    assert patch_mod["General"]["gameName"] == "Skyrim"
    assert dict(patch_mod["installedFiles"]) == {"1\\modid": "101", "1\\fileid": "1001", "size": "1"}
    assert not {"gamename", *(key.casefold() for key in NOTES)} & set(core_mod["General"])


def test_unselected_mod_ids_take_their_entries_with_them(tmp_path: Path):
    general = _meta(_to_mo2(tmp_path, {"identifiers": False, "version": False}) / "Patch Mod")["General"]
    assert general["notes"] == NOTES["notes"] and general["color"] == NOTES["color"]
    assert not {"gamename", "endorsed", "tracked", "ignoredversion"} & set(general)


def test_entries_of_an_existing_target_mod_stay(tmp_path: Path):
    def prepare(target: Path):
        mod = target / "mods" / "Patch Mod"
        mod.mkdir(parents=True)
        (mod / "shared.txt").write_text("Patch Mod", encoding="utf-8")
        (mod / "meta.ini").write_text(
            "[General]\nmodid=101\nversion=1.0\ninstallationFile=Patch Mod-101.7z\nnotes=mine\n"
            "comments={transfer:Src}\n[installedFiles]\nsize=1\n1\\modid=101\n1\\fileid=1001\n", encoding="utf-8")

    general = _meta(_to_mo2(tmp_path, {}, prepare) / "Patch Mod")["General"]
    assert general["notes"] == "mine"
    assert general["comments"] == "my favourite {transfer:Src}"
    assert general["endorsed"] == "1"


def _profile_to_vortex(tmp_path: Path, monkeypatch) -> dict:
    monkeypatch.setattr(profile_run, "make_mo2", lambda root, _profile: _source(root))
    messages, _before, rows = profile_run._run(tmp_path, monkeypatch, dependencies=False)
    assert "transfer_complete" in {item[0] for item in messages}, [item for item in messages if item[0] == "transfer_error"]
    return {key.decode(): json.loads(value) for key, value in rows.items()}


def test_mo2_to_vortex_keeps_the_game(tmp_path: Path, monkeypatch):
    rows = _profile_to_vortex(tmp_path, monkeypatch)
    games = {key.split("###")[3].split(" ")[0]: value for key, value in rows.items() if key.endswith("###downloadGame")}
    assert sorted(games.values()) == ["skyrim", "skyrimse"]
    domains = sorted(value for key, value in rows.items() if key.endswith("###modInfo###meta###domainName"))
    assert domains == ["skyrim", DOMAIN]
    assert any(value == "nxm://skyrim/mods/101/files/1001" for value in rows.values())


def test_an_archive_that_could_not_be_copied_is_not_reported_as_missing(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(vortex_direct, "_materialize_source_archive_for_vortex",
                        lambda *_args, **_kwargs: {"status": "copy_failed"})
    _profile_to_vortex(tmp_path, monkeypatch)
    log = "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in tmp_path.rglob("*.log"))
    assert any("could not be copied and verified" in line and "ERROR" in line for line in log.splitlines())
    assert "No archive file for a mod" not in log


def _vortex_record() -> dict:
    manifest, _files = vortex_export_to_manifest({
        "format": EXPORT_FORMAT, "game": {"id": GAME}, "profile": {"id": "p", "name": "P"},
        "mods": [{"id": "a", "name": "A", "nexusModId": "7", "nexusFileId": "8", "source": "nexus", "enabled": True,
                  "archiveName": "A.7z", "vortexAttributes": {"modId": 7, "fileId": 8, "downloadGame": "skyrim"},
                  "vortexDownloadMetadata": {"game": ["skyrim", "skyrimse"]}}],
    }, LOGGER)
    return manifest["mods"][0]


def test_vortex_export_names_the_game_and_the_target_folder_stays_first():
    record = _vortex_record()
    assert record["identifiers"]["nexusGameDomain"] == "skyrim"
    attributes = vortex_direct._mod_attributes(record, GAME, 0, 0, storage_key="A")
    assert attributes["downloadGame"] == "skyrim"
    row = vortex_direct._build_vortex_download_record(record, "A", GAME, 0, "archive")
    assert row["game"] == ["skyrimse", "skyrim"]  # MMT copies the file into the folder of the first game
    assert row["modInfo"]["nexus"]["ids"]["gameId"] == row["modInfo"]["meta"]["domainName"] == "skyrim"


def test_links_and_collections_use_the_game_of_the_mod():
    record = _vortex_record()
    assert member_domain(record, DOMAIN) == record_nexus_domain(record, GAME) == "skyrim"
    plan = build_archive_preflight_plan([
        {"modRef": "a", "name": "A", "nexusModId": 7, "nexusFileId": 8, "gameDomain": "skyrim",
         "queueJob": {"jobId": "1"}},
        {"modRef": "b", "name": "B", "nexusModId": 7, "nexusFileId": 8, "gameDomain": None,
         "queueJob": {"jobId": "2"}}], target_manager="MO2", game_domain=GAME)
    assert [item["modPageUrl"] for item in plan["categories"]["downloadRequired"]] == [
        "https://www.nexusmods.com/skyrim/mods/7", f"https://www.nexusmods.com/{DOMAIN}/mods/7"]


def test_a_shared_file_does_not_contain_private_notes():
    manifest = {"mods": [{"id": "a", "extensions": {"mo2": {"nativeGeneral": dict(NOTES)}}},
                         {"id": "b", "extensions": {"mo2": {"nativeGeneral": {"notes": "x"}}}}]}
    safe, _files, _stats = sanitize_portable_collection_export(manifest)
    assert set(safe["mods"][0]["extensions"]["mo2"]["nativeGeneral"]) == {
        "color", "ignoredVersion", "newestVersion", "nexusCategory"}
    assert "nativeGeneral" not in safe["mods"][1]["extensions"]["mo2"]
    assert manifest["mods"][0]["extensions"]["mo2"]["nativeGeneral"] == NOTES
