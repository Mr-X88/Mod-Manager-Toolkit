"""FOMOD check of a Wabbajack list and the way each mod is installed."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import shutil
import struct
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from mo2_vortex_bridge import collection_gui, vortex_direct, wabbajack, wabbajack_plan
from mo2_vortex_bridge.archive_preflight import installs_from_archive
from mo2_vortex_bridge.collection_gui import _WABBAJACK_MOD_FILES, CollectionTransferPanel
from mo2_vortex_bridge.wabbajack import read_wabbajack_modlist_document, xxhash64_base64
from mo2_vortex_bridge.wabbajack_plan import ModPlan, WabbajackPlan

LOGGER = logging.getLogger("test.wabbajack.plan")
ROWS = [["file_id", "nexus_mod_id"], ["name", "version"]]
MODULE = b"""<config><moduleName>M</moduleName><installSteps order="Explicit"><installStep name="Main">
<optionalFileGroups order="Explicit"><group name="Core" type="SelectExactlyOne"><plugins order="Explicit">
<plugin name="High"><files><file source="high/x.esp" destination="x.esp"/></files></plugin>
<plugin name="Low"><files><file source="low/x.esp" destination="x.esp"/></files></plugin>
</plugins></group></optionalFileGroups></installStep></installSteps></config>"""
FOMOD_FILES = {"fomod/ModuleConfig.xml": MODULE, "high/x.esp": b"high", "low/x.esp": b"low!"}
# The list does not say whether another mod that decides about the second page was there.
UNCLEAR_FILES = {**FOMOD_FILES, "fomod/ModuleConfig.xml": MODULE.replace(b"</installSteps>", b"""
<installStep name="Patch"><visible><fileDependency file="Other.esp" state="Active"/></visible><optionalFileGroups>
<group name="Note" type="SelectExactlyOne"><plugins order="Explicit"><plugin name="A"/><plugin name="B"/></plugins>
</group></optionalFileGroups></installStep></installSteps>""")}


def _choice(selected: str, other: str) -> str:
    return "[Plugins]\nFOMOD Plus\\fomod=" + json.dumps({"steps": [{"name": "Main", "groups": [{
        "name": "Core", "type": "SelectExactlyOne", "plugins": [selected], "deselected": [other]}]}]}) + "\n"


def _zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


class ListBuilder:
    """Builds a small .wabbajack file and can install it like Wabbajack."""

    def __init__(self) -> None:
        self.archives: dict[str, dict] = {}
        self.files: dict[str, bytes] = {}
        self.directives: list[dict] = []
        self.payloads: dict[str, bytes] = {}

    def inline(self, target: str, data: bytes) -> None:
        key = f"payload-{len(self.payloads)}"
        self.payloads[key] = data
        self.directives.append({"$type": "InlineFile", "To": target, "SourceDataID": key,
                                "Hash": xxhash64_base64(data), "Size": len(data)})

    def mod(self, name: str, contents: dict[str, bytes], chosen: dict[str, str], *, meta: str = "",
            kind: str = "FromArchive") -> None:
        extra = {}
        number = len(self.archives) + 1
        file_name, data = f"{name}.zip", _zip(contents)
        self.files[file_name] = data
        self.archives[file_name] = {"Name": file_name, "Size": len(data), "Hash": xxhash64_base64(data), "State": {
            "$type": "NexusDownloader, Wabbajack.Lib", "GameName": "SkyrimSpecialEdition",
            "ModID": number, "FileID": number * 10}}
        if kind == "PatchedFromArchive":
            extra["PatchID"] = f"patch-{number}"
            result = b"".join(contents[source] for source in chosen.values())  # one file in these tests
            self.payloads[extra["PatchID"]] = (
                b"OCTODELTA\x01\x04SHA1" + struct.pack("<i", 20) + hashlib.sha1(result).digest() + b">>>\x80"
                + struct.pack("<q", len(result)) + result)
        for target, source in chosen.items():
            self.directives.append({
                **extra,
                "$type": kind, "To": f"mods\\{name}\\{target}", "Size": len(contents[source]),
                "Hash": xxhash64_base64(contents[source]),
                "ArchiveHashPath": [self.archives[file_name]["Hash"], source]})
        self.inline(f"mods\\{name}\\meta.ini", (
            f"[General]\nmodid={number}\nversion=1.0\ninstallationFile={file_name}\n"
            f"[installedFiles]\n1\\modid={number}\n1\\fileid={number * 10}\nsize=1\n" + meta).encode())

    def write(self, path: Path) -> Path:
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("modlist", json.dumps({
                "Name": "List", "GameType": "SkyrimSpecialEdition", "Archives": list(self.archives.values()),
                "Directives": self.directives}))
            for key, data in self.payloads.items():
                archive.writestr(key, data)
        return path


def _install(list_file: Path, root: Path, downloads: Path) -> None:
    """Do what the Wabbajack CLI does with such a list."""
    document = read_wabbajack_modlist_document(list_file)
    by_hash = {xxhash64_base64(path.read_bytes()): path for path in downloads.iterdir() if path.suffix == ".zip"}
    assert {item["Hash"] for item in document["Archives"]} <= set(by_hash), "a download is missing"
    with zipfile.ZipFile(list_file) as source:
        for item in document["Directives"]:
            target = root / item["To"].replace("\\", "/")
            target.parent.mkdir(parents=True, exist_ok=True)
            if "SourceDataID" in item:
                target.write_bytes(source.read(item["SourceDataID"]))
            else:
                with zipfile.ZipFile(by_hash[item["ArchiveHashPath"][0]]) as archive:
                    target.write_bytes(archive.read(item["ArchiveHashPath"][1]))
    (root / "ModOrganizer.ini").write_text("[General]\ngameName=Skyrim Special Edition\n", encoding="utf-8")


def _build() -> ListBuilder:
    builder = ListBuilder()
    builder.mod("Plain", {"a.esp": b"plain"}, {"a.esp": "a.esp"})
    builder.mod("Wrapped", {"Top/Data/w.esp": b"wrapped"}, {"w.esp": "Top/Data/w.esp"})
    builder.mod("Known", FOMOD_FILES, {"x.esp": "high/x.esp"}, meta=_choice("High", "Low"))
    builder.mod("Bare", {**UNCLEAR_FILES, "readme.txt": b"bare"}, {"x.esp": "low/x.esp"})
    builder.mod("Unreadable", {"u.esp": b"u"}, {"u.esp": "u.esp"}, meta="[Plugins]\nFOMOD Plus\\fomod={broken\n")
    builder.mod("Patched", {"p.esp": b"patched"}, {"p.esp": "p.esp"}, kind="PatchedFromArchive")
    builder.mod("Trimmed", {"t.esp": b"t", "extra.esp": b"left out"}, {"t.esp": "t.esp"})
    builder.mod("Disabled", {"d.esp": b"d"}, {"d.esp": "d.esp"})
    builder.mod("Foreign", {"f.esp": b"f"}, {"f.esp": "f.esp"})
    order = ("Trimmed", "Patched", "Unreadable", "Bare", "Known", "Wrapped", "Plain")
    builder.inline("profiles\\Main\\modlist.txt", ("-Disabled\n" + "".join(f"+{name}\n" for name in order)).encode())
    builder.inline("profiles\\Other\\modlist.txt", b"+Foreign\n")
    return builder


def _mo2(root: Path) -> Path:
    for name in ("mods", "profiles", "downloads"):
        (root / name).mkdir(parents=True)
    (root / "ModOrganizer.exe").write_bytes(b"")  # never started, see _fake_mo2
    (root / "ModOrganizer.ini").write_text("[General]\ngameName=Skyrim Special Edition\n", encoding="utf-8")
    return root


def _installed(target: Path, folder: str, number: int, files: dict[str, bytes], meta: str = "") -> None:
    (target / "mods" / folder).mkdir()
    for name, data in files.items():
        (target / "mods" / folder / name).write_bytes(data)
    (target / "mods" / folder / "meta.ini").write_text(
        f"[General]\nmodid={number}\nversion=1.0\n[Bridge Metadata]\nnexusFileId={number * 10}\n"
        + meta, encoding="utf-8")


@pytest.fixture()
def setup(tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    builder = _build()
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    for name, data in builder.files.items():
        (downloads / name).write_bytes(data)
    return SimpleNamespace(
        builder=builder, file=builder.write(tmp_path / "list.wabbajack"), downloads=downloads,
        target=_mo2(tmp_path / "target"), root=tmp_path)


def _plan(setup, target="mo2", profile="Main", **options) -> WabbajackPlan:
    args = [str(setup.target), "Imported", _WABBAJACK_MOD_FILES, True, ROWS, False,
            {**collection_gui.DEFAULT_SELECTION, **options}]
    return wabbajack_plan.build_plan(setup.file, profile, setup.downloads, [], target, args, LOGGER)


def _ways(plan: WabbajackPlan) -> dict[str, tuple[str, str]]:
    return {mod.folder: (mod.fomod, plan.way(mod)) for mod in plan.mods}


def test_every_mod_gets_its_fomod_state_and_way(setup) -> None:
    plan = _plan(setup)
    assert _ways(plan) == {
        "Plain": ("none", "files"), "Wrapped": ("none", "files"), "Known": ("complete", "files"),
        "Bare": ("missing", "files"), "Unreadable": ("missing", "files"),
        "Patched": ("none", "files"), "Trimmed": ("none", "files"),
    }
    assert {mod.folder for mod in plan.mods if mod.archive_possible} == {"Plain", "Wrapped", "Known"}
    assert plan.missing == []
    assert "Disabled" in _ways(_plan(setup, transfer_deactivated_mods=True))
    assert set(_ways(_plan(setup, profile="Other"))) == {"Foreign"}

    plan.include_files = False
    assert {way for _state, way in _ways(plan).values()} == {"none"}


def test_a_missing_archive_is_checked_after_the_download(setup) -> None:
    for name in ("Plain", "Known", "Bare", "Unreadable"):
        (setup.downloads / f"{name}.zip").unlink()
    plan = _plan(setup)
    ways = _ways(plan)
    assert ways["Plain"] == ("unknown", "files")
    assert ways["Known"] == ("complete", "files"), "the FOMOD Plus data is part of the list"
    assert ways["Bare"] == ("unknown", "files")
    assert ways["Unreadable"][0] == "missing"
    assert {item["name"] for item in plan.missing} == {"Plain.zip", "Known.zip", "Bare.zip", "Unreadable.zip"}


def test_installed_mods_are_matched_and_other_choices_become_a_variant(setup) -> None:
    _installed(setup.target, "Mine", 1, {"a.esp": b"plain"})
    _installed(setup.target, "Known", 3, {"x.esp": b"low!"}, _choice("Low", "High"))
    _installed(setup.target, "Bare", 4, {"x.esp": b"low!"})
    (setup.downloads / "Bare.zip").unlink()
    before = {path: path.read_bytes() for path in setup.target.rglob("*") if path.is_file()}
    plan = _plan(setup)
    mods = {mod.folder: mod for mod in plan.mods}
    assert (_ways(plan)["Plain"][1], mods["Plain"].target, mods["Plain"].identical) == ("skip", "Mine", True)
    assert (_ways(plan)["Known"][1], mods["Known"].same_choice) == ("variant", False)
    assert (_ways(plan)["Bare"][1], mods["Bare"].identical) == ("skip", True)
    assert plan.missing == [], "an installed mod needs no download"
    assert before == {path: path.read_bytes() for path in setup.target.rglob("*") if path.is_file()}

    (setup.target / "mods" / "Known" / "meta.ini").write_text(
        (setup.target / "mods" / "Known" / "meta.ini").read_text(encoding="utf-8").replace(
            _choice("Low", "High"), _choice("High", "Low")), encoding="utf-8")
    assert _ways(_plan(setup))["Known"] == ("complete", "skip")


def test_reduced_list_contains_only_what_is_needed(setup) -> None:
    _installed(setup.target, "Mine", 1, {"a.esp": b"plain"})
    (setup.downloads / "Plain.zip").unlink()
    plan = _plan(setup)
    original = setup.file.read_bytes()
    reduced = wabbajack_plan.write_reduced_list(setup.file, setup.root / "small.wabbajack", plan, LOGGER)
    document = read_wabbajack_modlist_document(reduced)
    names = {item["Name"] for item in document["Archives"]}
    assert names == {f"{name}.zip" for name in ("Wrapped", "Known", "Bare", "Unreadable", "Patched", "Trimmed")}
    assert setup.file.read_bytes() == original

    _install(reduced, setup.root / "install", setup.downloads)
    wabbajack_plan.add_supplied_mods(plan, setup.root / "install" / "mods", LOGGER)
    mods = setup.root / "install" / "mods"
    assert (mods / "Plain" / "a.esp").read_bytes() == b"plain"
    assert "Plain.zip" in (mods / "Plain" / "meta.ini").read_text(encoding="utf-8"), "the meta.ini of the list stays"
    assert (mods / "Known" / "x.esp").read_bytes() == b"high"
    assert not (mods / "Foreign" / "f.esp").exists()
    assert (setup.root / "install" / "profiles" / "Main" / "modlist.txt").is_file()


def test_reduced_list_keeps_bsa_parts_of_needed_mods_and_drops_unused_patches(tmp_path) -> None:
    def item(kind, target, digest="", **values):
        return {"$type": kind, "To": target, **({"ArchiveHashPath": [digest, "x"]} if digest else {}), **values}
    directives = [
        item("CreateBSA", "mods\\A\\a.bsa", TempID="1"), item("CreateBSA", "mods\\B\\b.bsa", TempID="2"),
        item("FromArchive", "TEMP_BSA_FILES\\1\\x", "ha"), item("FromArchive", "TEMP_BSA_FILES\\2\\x", "hb"),
        item("PatchedFromArchive", "mods\\A\\p", "ha", PatchID="pa"),
        item("PatchedFromArchive", "mods\\B\\p", "hb", PatchID="pb"),
        item("InlineFile", "mods\\B\\meta.ini", SourceDataID="mb"), item("FromArchive", "tool.exe", "ht"),
    ]
    source = tmp_path / "s.wabbajack"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("modlist", json.dumps({
            "Archives": [{"Hash": value} for value in ("ha", "hb", "ht")], "Directives": directives}))
        for name in ("pa", "pb", "mb", "modlist-image.png"):
            archive.writestr(name, name)
    plan = WabbajackPlan(missing=[], downloads_root="", mods=[ModPlan("A")])
    out = wabbajack_plan.write_reduced_list(source, tmp_path / "o.wabbajack", plan, LOGGER)
    document = read_wabbajack_modlist_document(out)
    assert [value["To"] for value in document["Directives"]] == [
        "mods\\A\\a.bsa", "TEMP_BSA_FILES\\1\\x", "mods\\A\\p", "mods\\B\\meta.ini"]
    assert document["Archives"] == [{"Hash": "ha"}]
    assert set(zipfile.ZipFile(out).namelist()) == {"modlist", "pa", "mb", "modlist-image.png"}


def _importer(setup, monkeypatch, external, window=False):
    """Return the Wabbajack import into MO2 as a function."""
    originals = setup.root / "originals"
    originals.mkdir()
    record = {"title": "List", "canInstall": True, "game": "skyrimspecialedition"}
    (originals / wabbajack.original_list_filename(record)).write_bytes(setup.file.read_bytes())
    monkeypatch.setattr(wabbajack, "verify_original_list", lambda *_args: {})
    base = "mo2_vortex_bridge."
    monkeypatch.setattr(base + "vortex_direct.ensure_mod_managers_closed", lambda **_kwargs: None)
    monkeypatch.setattr(base + "backup_manager.new_pre_transfer_backup_path", lambda _name: setup.root / "b.mvtbackup")
    monkeypatch.setattr(base + "mo2_archive_installer.launch_mo2_archive_queue",
                        lambda *_a, **_k: pytest.fail("MMT installs the mods itself"))

    monkeypatch.setattr(wabbajack, "run_official_installer",
                        lambda *_a, **_k: pytest.fail("MMT installs the list without Wabbajack"))
    if window:
        monkeypatch.setattr(base + "wabbajack_installer.install_list",
                            lambda *_a, **_k: pytest.fail("the finished installation has to be used"))
    panel = CollectionTransferPanel.__new__(CollectionTransferPanel)
    panel._t = lambda key, **_values: key
    panel.app = SimpleNamespace(project_root=setup.root)
    panel._request_worker_archive_preflight = lambda _plan: pytest.fail("the list was already confirmed")
    context = SimpleNamespace(logger=LOGGER, progress=lambda *_args: None, check_cancelled=lambda: None,
                              cancel_event=threading.Event())
    options = {"include_mod_files": True, "args": (
        str(setup.target), "Imported", _WABBAJACK_MOD_FILES, True, ROWS, True,
        dict(collection_gui.DEFAULT_SELECTION))}

    def step(row, previous):
        return panel._wabbajack_import_worker(
            context, row, "mo2", options, str(external.root / "Wabbajack.exe") if window else "cli",
            str(originals), str(setup.downloads), False, [], previous)
    return record, step


@pytest.mark.parametrize("window", [False, True])
def test_mmt_installs_the_whole_list_and_links_the_archives(setup, monkeypatch, external, window) -> None:
    """Check, confirm, install the reduced list and import it into MO2."""
    _installed(setup.target, "Known", 3, {"x.esp": b"low!"}, _choice("Low", "High"))
    _installed(setup.target, "Mine", 2, {"w.esp": b"wrapped"})
    _installed(setup.target, "Bare", 4, {"x.esp": b"high"})
    _installed(setup.target, "Same", 5, {"u.esp": b"u"})
    _installed(setup.target, "Other", 5, {"u.esp": b"u2"})
    record, step = _importer(setup, monkeypatch, external, window)
    result = step(record, None)
    assert [item["name"] for item in result["profileCandidates"]] == ["Main", "Other"]
    assert result["request"][0] is record
    result = step({**record, "profileName": "Main"}, None)
    plan = result["pendingManualDownloads"]
    own = setup.target / "MMT Wabbajack Downloads" / "install"
    assert (plan.install_root, plan.installed) == (str(own) if window else "", False)
    if window:
        external.module.start_wabbajack(plan, str(external.root / "Wabbajack.exe"), "List", LOGGER)
        _install(Path(external.started[0][1]), own, setup.downloads)
        plan = step({**record, "profileName": "Main"}, plan)["pendingManualDownloads"]
        assert plan.installed
    plan.confirmed = True
    result = step({**record, "profileName": "Main"}, plan)
    assert not own.exists(), "the installation is removed after the transfer"

    mods = setup.target / "mods"
    assert result["destination"] == "MO2 Profile"
    known = next(path for path in mods.iterdir() if path.name.startswith("Known [FOMOD-"))
    assert (known / "x.esp").read_bytes() == b"high"
    assert (mods / "Plain" / "a.esp").read_bytes() == b"plain"
    from mo2_vortex_bridge.companion import _read_ini
    for folder, name in ((mods / "Plain", "Plain.zip"), (known, "Known.zip"), (mods / "Patched", "Patched.zip")):
        general = _read_ini(folder / "meta.ini")["General"]
        archive = setup.target / "downloads" / name
        assert (general["installationfile"], int(general["modid"]) > 0) == (name, True)
        assert archive.read_bytes() == (setup.downloads / name).read_bytes()
        assert _read_ini(Path(f"{archive}.meta"))["General"]["installed"] == "true", "MO2 shows it as installed"
    assert "fomod" in (known / "meta.ini").read_text(encoding="utf-8").casefold(), "the choices are stored"
    assert not (setup.target / "downloads" / "Wrapped.zip").exists(), "nothing changes for an installed mod"
    assert (mods / "Known" / "x.esp").read_bytes() == b"low!", "the installed variant stays"
    assert (mods / "Bare" / "x.esp").read_bytes() == b"high", "the installed mod stays"
    bare = next(path for path in mods.iterdir() if path.name.startswith("Bare [FOMOD-"))
    assert (bare / "x.esp").read_bytes() == b"low!"
    assert (mods / "Patched" / "p.esp").read_bytes() == b"patched"
    assert not (mods / "Wrapped").exists() and not (mods / "Foreign").exists()
    lines = (setup.target / "profiles" / "Imported" / "modlist.txt").read_text(encoding="utf-8").splitlines()
    active = [line[1:] for line in lines if line.startswith("+")]
    assert active == ["Trimmed", "Patched", "Same", bare.name, known.name, "Mine", "Plain"]
    assert not list((setup.root / "Wabbajack" / "TemporaryInstallations").iterdir())


def test_archives_belong_to_the_mods_that_mmt_installs(setup) -> None:
    plan = _plan(setup)
    mods = _by_name(plan)
    mods["Known"].supplied = True
    mods["Trimmed"].archives.append(dict(mods["Plain"].archives[0], name="Second.zip"))
    manifest = {"mods": [
        {"id": name, "archive": {"fileName": file}, "extensions": {"mo2": {"sourceFolderName": name}}}
        for name, file in (("Plain", "Renamed in MO2.zip"), ("Known", "Known.zip"), ("Trimmed", "Second.zip"),
                           ("Patched", ""), ("Foreign", "Foreign.zip"))]}
    path = Path(mods["Plain"].archives[0]["path"])
    assert wabbajack_plan.list_archives(plan, manifest) == {"Renamed in MO2.zip": path, "Second.zip": path}
    manifest["mods"][2]["archive"]["fileName"] = "Unknown.zip"
    assert set(wabbajack_plan.list_archives(plan, manifest)) == {"Renamed in MO2.zip"}, "two archives: no guess"


def test_route_gate() -> None:
    root_mod = {"extensions": {"rootInjector": {"isRootMod": True}}}
    assert installs_from_archive(True, "a", root_mod) and not installs_from_archive(False, "a")
    chosen = frozenset({"a"})
    assert installs_from_archive(chosen, "a", {}) and not installs_from_archive(chosen, "b", {})
    assert not installs_from_archive(chosen, "a", root_mod)


def test_vortex_queues_only_the_chosen_mods(tmp_path) -> None:
    downloads, staging = tmp_path / "downloads", tmp_path / "staging"
    downloads.mkdir(), staging.mkdir()
    records = []
    for number, name in enumerate(("A", "B"), 1):
        folder = tmp_path / "MO2" / "mods" / name
        folder.mkdir(parents=True)
        (folder / "x.esp").write_bytes(b"x")
        (downloads / f"{name}.zip").write_bytes(_zip({"x.esp": b"x"}))
        (downloads / f"{name}.zip.meta").write_text(f"[General]\nmodID={number}\nfileID={number}\n", encoding="utf-8")
        records.append({"id": name, "name": name, "version": "1.0", "archive": {"fileName": f"{name}.zip"},
                        "identifiers": {"nexusModId": number, "nexusFileId": number},
                        "extensions": {"mo2": {"sourceFolderName": name}}})
    _patch, report, _folders, new_mods = vortex_direct._prepare_mod_entries(
        manifest={"source": {"manager": "mo2"}, "game": {"domain": "skyrimse"}, "mods": records,
                  "profiles": [{"name": "Main", "mods": [
                      {"modRef": name, "enabled": True, "priority": index} for index, name in enumerate("AB")]}],
                  "extensions": {"transferSelection": {"profile_membership": True}}},
        source_root=tmp_path / "MO2", target_state={"settings": {}, "persistent": {"mods": {"skyrimse": {}}}},
        game_id="skyrimse", staging_root=staging, target_profile_name="Imported", use_hardlinks=False, logger=LOGGER,
        include_mod_rules=False, include_mod_files=False, defer_profile_activation=True, target_user_data_root=tmp_path,
        matching_rows=ROWS, source_download_directory=downloads, archive_file_installer=frozenset({"A"}))
    assert [job["sourceModRef"] for job in report["archiveInstallQueueJobs"]] == ["A"]
    assert report["archiveInstallQueueJobs"][0]["archivePath"] == str((downloads / "A.zip").resolve())
    assert not new_mods and not list(staging.iterdir())


@pytest.mark.parametrize("wabbajack_import", [True, False])
def test_vortex_profile_gets_the_mod_files_like_a_profile_transfer(tmp_path, monkeypatch, wabbajack_import) -> None:
    calls = []
    base = "mo2_vortex_bridge."
    monkeypatch.setattr(collection_gui, "inspect_bundle", lambda *_a, **_k: {})
    monkeypatch.setattr(collection_gui, "import_bundle_to_vortex_profile",
                        lambda *_args, **options: calls.append(options) or {"operation": "done", "report": {}})
    monkeypatch.setattr(collection_gui, "prepare_collection_bundle_for_root_injector", lambda *_a, **_k: {})
    monkeypatch.setattr(collection_gui, "load_collection_state", lambda *_a, **_k: ({}, tmp_path, ""))
    monkeypatch.setattr(collection_gui, "load_vortex_leveldb_state", lambda *_a, **_k: {})
    monkeypatch.setattr(collection_gui, "vortex_profile_management_enabled", lambda _state: True)
    monkeypatch.setattr(base + "vortex_archive_installer.launch_vortex_archive_queue",
                        lambda *_a, **_k: pytest.fail("Vortex is not opened"))
    monkeypatch.setattr(base + "backup_manager.new_pre_transfer_backup_path", lambda _name: tmp_path / "b")
    monkeypatch.setattr(base + "vortex_direct.ensure_mod_managers_closed", lambda **_kwargs: None)
    panel = CollectionTransferPanel.__new__(CollectionTransferPanel)
    panel._t = lambda key, **_values: key
    context = SimpleNamespace(
        logger=LOGGER, progress=lambda *_args: None, check_cancelled=lambda: None, rollback_backup_path="backup")
    if wabbajack_import:
        context.source_downloads, context.target_choices = "wabbajack-downloads", {"A": None}
    result = panel._import_bundle_worker(
        context, str(tmp_path / "bundle.mvtb"), "vortex_profile", str(tmp_path), "skyrimse", "New", "files.zip", True,
        "vortex-downloads", ROWS, True, {**collection_gui.DEFAULT_SELECTION, "mvtb_archive_file_installer": False})
    assert result["destination"] == "Vortex Profile"
    (call,) = calls
    assert (call["include_mod_files"], call["sidecar_path"], call["archive_file_installer"]) == (True, "files.zip", False)
    assert call["fomod_version_matching"] is True and not call.get("planning_only")
    assert (call["source_download_directory"], call["target_choices"]) == (
        ("wabbajack-downloads", {"A": None}) if wabbajack_import else ("vortex-downloads", {}))


@pytest.mark.parametrize("rows, expected", [
    (["# note", "+New", "+Top", "+Low", "-Rest"], ["# note", "+Top", "+New", "+Low", "-Rest"]),
    (["+New", "+Top", "-Rest"], ["+Top", "+New", "-Rest"]),
    (["# note", "+New", "-Rest"], ["# note", "+New", "-Rest"]),
])
def test_installed_mod_moves_to_its_place(tmp_path, rows, expected) -> None:
    from mo2_vortex_bridge.transfer import _place_installed_mods
    modlist = tmp_path / "modlist.txt"
    modlist.write_text("\n".join(rows) + "\n", encoding="utf-8")
    present = {row[1:] for row in rows}
    targets = {name: tmp_path / name for name in ("Top", "New", "Low") if name in present}
    assert _place_installed_mods(modlist, ["Top", "New", "Low"], set(), targets, {"New": "New"}, LOGGER) == 1
    assert modlist.read_text(encoding="utf-8").splitlines() == expected
    _place_installed_mods(modlist, ["Top", "New", "Low"], {"New"}, targets, {"New": "New"}, LOGGER)
    assert "-New" in modlist.read_text(encoding="utf-8").splitlines(), "a disabled mod stays disabled"


def test_profile_choice_shows_the_fomod_plus_data(setup) -> None:
    candidates = {item["name"]: item for item in wabbajack_plan.profile_candidates(setup.file, {}, LOGGER)}
    assert {name: item["fomodStates"] for name, item in candidates.items()} == {
        "Main": {"plus": 1, "list": 0, "missing": 1}, "Other": {"plus": 0, "list": 0, "missing": 0}}


def test_profile_choice_counts_every_fomod_state_without_copying(setup) -> None:
    _recoverable(setup, "Derived")
    _installed(setup.target, "Known", 3, {"x.esp": b"low!"}, _choice("Low", "High"))
    empty = setup.root / "empty"
    args = [str(setup.target), "Imported", _WABBAJACK_MOD_FILES, True, ROWS, False,
            dict(collection_gui.DEFAULT_SELECTION)]
    candidates = wabbajack_plan.profile_candidates(setup.file, {}, LOGGER)
    wabbajack_plan.add_fomod_states(setup.file, candidates, empty, [str(setup.downloads)], "mo2", args, LOGGER)
    assert not empty.exists(), "a preview copies nothing"
    states = {item["name"]: item["fomodStates"] for item in candidates}
    assert states["Main"] == {"none": 4, "plus": 0, "list": 1, "both": 0, "different": 1, "missing": 2, "unknown": 0}
    # The list alone must not count worked out choices as FOMOD Plus data.
    again = {item["name"]: item["fomodStates"] for item in wabbajack_plan.profile_candidates(setup.file, {}, LOGGER)}
    assert again["Main"] == {"plus": 1, "list": 1, "missing": 1}


def test_fomod_plus_data_is_compared_with_the_list(setup) -> None:
    assert _by_name(_plan(setup))["Known"].fomod_state == "both"
    setup.builder.mod("Contradicts", {**FOMOD_FILES, "note.txt": b"other archive"}, {"x.esp": "low/x.esp"},
                      meta=_choice("High", "Low"))
    setup.builder.inline("profiles\\Third\\modlist.txt", b"+Contradicts\n+Known\n")
    (setup.downloads / "Contradicts.zip").write_bytes(setup.builder.files["Contradicts.zip"])
    setup.builder.write(setup.file)
    mods = _by_name(_plan(setup, profile="Third"))
    assert (mods["Contradicts"].fomod_state, mods["Known"].fomod_state) == ("plus", "both")
    (setup.downloads / "Known.zip").unlink()
    assert _by_name(_plan(setup, profile="Third"))["Known"].fomod_state == "plus", "not comparable without the archive"


def test_unknown_choices_need_identical_files_or_become_a_variant(setup) -> None:
    """The case of a FOMOD mod without FOMOD Plus data in the list."""
    _installed(setup.target, "Bare", 4, {"x.esp": b"high"})
    _installed(setup.target, "Known", 3, {"x.esp": b"high", "more.esp": b"from another option"})
    plan = _plan(setup)
    mods = {mod.folder: mod for mod in plan.mods}
    assert (plan.way(mods["Bare"]), mods["Bare"].unproven, mods["Bare"].target) == ("variant", True, "Bare")
    assert plan.way(mods["Known"]) == "variant", "one more file means another choice"
    manifest = {"mods": [{"id": name, "extensions": {"mo2": {"sourceFolderName": name}}} for name in mods]}
    assert wabbajack_plan.target_choices(plan, manifest) == {"Bare": None, "Known": None}

    # The variant of an earlier import is found, also with several matching mods.
    _installed(setup.target, "Bare [FOMOD-1]", 4, {"x.esp": b"low!", "meta.ini.backup-1": b"made by MMT"})
    plan = _plan(setup)
    mods = {mod.folder: mod for mod in plan.mods}
    assert (plan.way(mods["Bare"]), mods["Bare"].target) == ("skip", "Bare [FOMOD-1]")
    assert wabbajack_plan.target_choices(plan, manifest) == {"Bare": "Bare [FOMOD-1]", "Known": None}

    shutil.rmtree(setup.target / "mods" / "Bare [FOMOD-1]")
    plan = _plan(setup, mvtb_fomod_version_matching=False)
    assert not any(mod.unproven for mod in plan.mods), "the user switched the FOMOD comparison off"


def test_mod_without_fomod_stays_matched_when_its_files_differ(setup) -> None:
    _installed(setup.target, "Mine", 1, {"a.esp": b"edited"})
    plan = _plan(setup)
    mod = next(mod for mod in plan.mods if mod.folder == "Plain")
    assert (plan.way(mod), mod.identical, mod.unproven) == ("skip", False, False)


def _nexus_answers(setup, monkeypatch, silent=()):
    """Answer the archive queries like the public API of Nexus Mods."""
    from mo2_vortex_bridge import nexus_file_contents
    import re
    by_file = {row["State"]["FileID"]: name for name, row in setup.builder.archives.items()}
    queries = []

    def post(query, **_options):
        queries.append(query)
        if "legacyModsByDomain" in query:
            return {"data": {"legacyModsByDomain": {"nodes": [{"gameId": 1704}]}}}
        data = {}
        for kind, index, file_id in re.findall(r"(all|fomod)(\d+): modFileContents.*?fileId:\[\{value:(\d+)", query):
            name = by_file[int(file_id)]
            with zipfile.ZipFile(io.BytesIO(setup.builder.files[name])) as archive:
                paths = [] if name in silent else archive.namelist()
            if kind == "fomod":
                paths = [path for path in paths if path.lower().endswith("moduleconfig.xml")]
            data[kind + index] = {"totalCount": len(paths), "nodes": [{"filePath": path} for path in paths]}
        return {"data": data}
    monkeypatch.setattr(nexus_file_contents, "_post_graphql", post)
    return queries


def test_nexus_tells_about_fomod_before_the_download(setup, monkeypatch) -> None:
    queries = _nexus_answers(setup, monkeypatch, silent={"Wrapped.zip"})
    for path in setup.downloads.iterdir():
        path.unlink()
    plan = _plan(setup)
    assert _ways(plan) == {
        "Plain": ("none", "files"), "Wrapped": ("unknown", "files"), "Known": ("complete", "files"),
        "Bare": ("missing", "files"), "Unreadable": ("missing", "files"),
        "Patched": ("none", "files"), "Trimmed": ("none", "files")}
    assert len(plan.missing) == 7
    count = len(queries)
    _plan(setup)
    assert len(queries) == count + 1, "only the archive without an answer is asked for again"


@pytest.fixture()
def external(tmp_path, monkeypatch):
    """A Wabbajack folder and user folders without the real ones."""
    from mo2_vortex_bridge import wabbajack_external
    root = tmp_path / "Games" / "Wabbajack"
    (root / "4.3.2.2" / "cli").mkdir(parents=True)
    for name in ("Wabbajack.exe", "4.3.2.2/Wabbajack.exe", "4.3.2.2/cli/wabbajack-cli.exe"):
        (root / name).write_bytes(b"")
    settings = tmp_path / "user" / "Wabbajack" / "saved_settings"
    settings.mkdir(parents=True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "user"))
    monkeypatch.setattr(wabbajack_external, "_special_folders", lambda: [tmp_path / "user"])
    started = []
    monkeypatch.setattr(
        wabbajack_external, "subprocess", SimpleNamespace(Popen=lambda args, **_kwargs: started.append(args)))
    return SimpleNamespace(module=wabbajack_external, root=root, settings=settings, started=started)


def test_wabbajack_gets_only_the_needed_mods_and_the_folders_of_the_plan(setup, external) -> None:
    _installed(setup.target, "Mine", 1, {"a.esp": b"plain"})
    (setup.downloads / "Known.zip").unlink()
    plan = _plan(setup)
    plan.install_root = str(setup.root / "own" / "install")
    original = setup.file.read_bytes()
    external.module.start_wabbajack(plan, str(external.root / "Wabbajack.exe"), "My List", LOGGER)
    (program, list_file), = external.started
    assert Path(program) == external.root / "4.3.2.2" / "Wabbajack.exe"
    names = {item["Name"] for item in read_wabbajack_modlist_document(Path(list_file))["Archives"]}
    assert "Known.zip" in names and "Plain.zip" not in names, "the installed mod is left out, also with a local archive"
    saved, = external.settings.iterdir()
    values = json.loads(saved.read_text(encoding="utf-8"))
    assert (values["ModListLocation"], values["InstallLocation"], values["DownloadLocation"]) == (
        list_file, plan.install_root, plan.downloads_root)
    assert setup.file.read_bytes() == original and Path(list_file) != setup.file


def test_wabbajack_folders_lie_beside_the_mods_and_spare_the_downloads_of_the_managers(tmp_path, external) -> None:
    program = external.root / "4.3.2.2" / "Wabbajack.exe"
    find = external.module.external_folders
    mods = tmp_path / "MO2" / "mods"
    base = tmp_path / "MO2" / "MMT Wabbajack Downloads"
    shared = tmp_path / "Downloads" / "skyrimse"
    assert find(program, tmp_path / "dl", mods, [shared]) == (base / "install", tmp_path / "dl")
    for refused in (shared, shared.parent, shared / "sub", tmp_path / "user" / "x", external.root / "dl"):
        assert find(program, refused, mods, [shared]) == (base / "install", base / "downloads")
    beside_program = tmp_path / "Games" / "MMT Wabbajack Downloads"
    for unusable in (None, tmp_path / "user" / "Vortex" / "mods"):
        assert find(program, tmp_path / "dl", unusable)[0] == beside_program / "install"


def test_the_managers_tell_their_mod_folder(setup, monkeypatch) -> None:
    from mo2_vortex_bridge import vortex_leveldb, wabbajack_external
    game = setup.root / "Spiele ä" / "Skyrim Copy"
    game.mkdir(parents=True)
    ini = setup.target / "ModOrganizer.ini"
    assert wabbajack_external.manager_folders("mo2", [str(setup.target)], LOGGER) == (setup.target / "mods", None)
    escaped = str(game).replace("\\", "\\\\")
    for value in (f"@ByteArray({escaped})", f"@ByteArray({escaped})".replace("ä", r"\xc3\xa4"), game.as_posix()):
        ini.write_text(f"[General]\ngamePath={value}\n", encoding="utf-8")
        assert wabbajack_external.manager_folders("mo2", [str(setup.target)], LOGGER)[1] == game, value
    staging = setup.root / "staging"
    monkeypatch.setattr(vortex_leveldb, "load_vortex_leveldb_state", lambda *_args: {
        "persistent": {"mods": {"skyrimse": {}}}, "settings": {
            "mods": {"installPath": {"skyrimse": str(staging)}},
            "gameMode": {"discovered": {"skyrimse": {"path": str(game)}}}}})
    assert wabbajack_external.manager_folders(
        "vortex_profile", [str(setup.root), "skyrimse"], LOGGER) == (staging, game)
    assert wabbajack_external.manager_folders("mo2", [str(setup.root / "gone")], LOGGER) == (None, None)


def _game_file(builder: ListBuilder, name: str, data: bytes, mod: str = "Cleaned", **state) -> None:
    builder.archives[name] = {"Name": f"Data_{name}", "Size": len(data), "Hash": xxhash64_base64(data), "State": {
        "$type": "GameFileSourceDownloader, Wabbajack.Lib", "Game": "SkyrimSpecialEdition",
        "GameFile": f"Data\\{name}", "GameVersion": "1.7.104.0", **state}}
    builder.directives.append({
        "$type": "PatchedFromArchive", "To": f"mods\\{mod}\\{name}", "Size": 1, "Hash": "x",
        "ArchiveHashPath": [xxhash64_base64(data)], "PatchID": "none"})


def test_game_files_come_from_the_game_folder_of_the_manager(setup, monkeypatch) -> None:
    from mo2_vortex_bridge import skyrim_patch_sources, wabbajack_game_files as game_files
    _game_file(setup.builder, "Update.esm", b"update")
    _game_file(setup.builder, "Dawnguard.esm", b"dawnguard")
    _game_file(setup.builder, "Gone.esm", b"gone")
    _game_file(setup.builder, "Escape.esm", b"escape", GameFile="..\\secret.esm")
    _game_file(setup.builder, "Unused.esm", b"unused", mod="Foreign")
    _game_file(setup.builder, "Oblivion.esm", b"oblivion", Game="Oblivion")
    main = next(item for item in setup.builder.directives if item["To"] == "profiles\\Main\\modlist.txt")
    data = setup.builder.payloads[main["SourceDataID"]] + b"+Cleaned\n"
    setup.builder.payloads[main["SourceDataID"]] = data
    main.update(Hash=xxhash64_base64(data), Size=len(data))
    setup.builder.write(setup.file)
    game = setup.root / "Skyrim Copy"
    (game / "Data").mkdir(parents=True)
    (setup.root / "secret.esm").write_bytes(b"escape")
    contents = {"Update.esm": b"update", "Dawnguard.esm": b"DAWNGUARD", "Unused.esm": b"unused", "Oblivion.esm": b"oblivion"}
    for name, data in contents.items():
        (game / "Data" / name).write_bytes(data)
    monkeypatch.setattr(skyrim_patch_sources, "read_windows_file_version", lambda path: (
        "1.5.97.0" if path == game / "SkyrimSE.exe" else None))
    before = set(setup.downloads.iterdir())
    for _again in range(2):
        plan = _plan(setup)
        game_files.provide_game_files(plan, game, LOGGER)
        assert plan.missing == [], "game files are no downloads for the user"
        assert (plan.game_folder, plan.game_version, plan.list_game_version) == (str(game), "1.5.97.0", "1.7.104.0")
        assert plan.game_files_absent == ["Dawnguard.esm", "Gone.esm", "secret.esm"]
        new, = set(setup.downloads.iterdir()) - before
        assert (new.name, new.read_bytes()) == ("Data_Update.esm", b"update")
    assert {path.name: path.read_bytes() for path in (game / "Data").iterdir()} == contents, "the game is only read"
    plan = _plan(setup)
    game_files.provide_game_files(plan, None, LOGGER)
    assert (plan.game_folder, plan.game_files_absent) == ("", [])
    assert game_files.version_differs("1.5.97.0", "1.7.104.0")
    assert not any(game_files.version_differs(*pair) for pair in (("1.5.97", "1.5.97.0"), ("", "1"), ("1", "")))


def test_installed_files_name_the_game_folder_of_the_manager(setup) -> None:
    from mo2_vortex_bridge.wabbajack_game_files import set_game_folder
    form = "{--||%s_PATH_MAGIC_%s||--}"
    source = "\n".join(form % (name, kind) for name in ("GAME", "MO2", "DOWNLOAD")
                       for kind in ("BACK", "DOUBLE_BACK", "FORWARD"))
    for target in ("mods\\Plain\\tool.ini", "ModOrganizer.ini"):
        setup.builder.inline(target, source.encode())
        setup.builder.directives[-1]["$type"] = "RemappedInlineFile"
    setup.builder.write(setup.file)
    install, game = Path("D:/own/install"), Path("D:/Games/Skyrim Copy")
    real = setup.root / "install"
    _install(setup.file, real, setup.downloads)
    main = (real / "ModOrganizer.ini").read_bytes()
    assert set_game_folder(setup.file, real, install, game, LOGGER) == 1
    lines = (real / "mods" / "Plain" / "tool.ini").read_text(encoding="utf-8").splitlines()
    for folder, group in zip((game, real, install), (lines[:3], lines[3:6], lines[6:])):
        path = str(folder)
        assert group == [path, path.replace("\\", "\\\\"), path.replace("\\", "/")]
    assert (real / "ModOrganizer.ini").read_bytes() == main


def test_finished_installation_is_recognized(setup) -> None:
    plan = _plan(setup)
    install = setup.root / "install"
    assert not wabbajack_plan.installation_complete(install, setup.file, plan)
    reduced = wabbajack_plan.write_reduced_list(setup.file, setup.root / "small.wabbajack", plan, LOGGER)
    _install(reduced, install, setup.downloads)
    assert wabbajack_plan.installation_complete(install, setup.file, plan)
    (install / wabbajack_plan._TEMP_BSA).mkdir()
    assert not wabbajack_plan.installation_complete(install, setup.file, plan), "Wabbajack still works"
    (install / wabbajack_plan._TEMP_BSA).rmdir()
    order = install / "profiles" / "Main" / "modlist.txt"
    content = order.read_bytes()
    order.write_bytes(b"+Other list")
    assert not wabbajack_plan.installation_complete(install, setup.file, plan), "installation of another list"
    order.write_bytes(content)
    file = install / "mods" / "Plain" / "a.esp"
    file.write_bytes(b"half")
    assert not wabbajack_plan.installation_complete(install, setup.file, plan)
    file.unlink()
    assert not wabbajack_plan.installation_complete(install, setup.file, plan)
    _installed(setup.target, "Mine", 1, {"a.esp": b"plain"})
    assert wabbajack_plan.installation_complete(install, setup.file, _plan(setup)), "the mod is not needed any more"


def test_saved_folders_use_the_key_of_wabbajack(tmp_path, external) -> None:
    """The name of a file that Wabbajack 4.3 wrote for this list."""
    file = tmp_path / "ModdingLinked_@@_ADragonbornsFate.wabbajack"
    assert external.module._remember_folders(file, tmp_path / "i", tmp_path / "d")
    assert [path.name for path in external.settings.iterdir()] == ["install-settings-097dd0cf6945bc30.json"]


def test_mo2_build_has_only_mods_that_install_without_questions(setup, monkeypatch) -> None:
    from mo2_vortex_bridge import wabbajack_external
    _nexus_answers(setup, monkeypatch)
    for path in setup.downloads.iterdir():
        path.unlink()
    _installed(setup.target, "Mine", 2, {"w.esp": b"wrapped"})
    plan = _plan(setup)
    output = setup.root / "builds" / "list.json"
    assert wabbajack_external.write_mo2_build(plan, output) == 2
    build = json.loads(output.read_text(encoding="utf-8"))
    assert (build["format"], build["format_version"], build["nexus_game_domain"]) == (
        "download-source-reference", 1, "skyrimspecialedition")
    rows = {row["installed_name"]: row for row in build["mods"]}
    assert rows == {
        "Plain": {"installed_name": "Plain", "nexus_mod_id": 1, "nexus_file_id": 10,
                  "files_url": "https://www.nexusmods.com/skyrimspecialedition/mods/1?tab=files&file_id=10"},
        "Known": {"installed_name": "Known", "nexus_mod_id": 3, "nexus_file_id": 30,
                  "files_url": "https://www.nexusmods.com/skyrimspecialedition/mods/3?tab=files&file_id=30",
                  "choices": {"type": "fomod", "options": [
                      {"name": "Main", "groups": [{"name": "Core", "choices": [{"name": "High"}]}]}]}}}


def test_mo2_plugin_is_detected_and_mo2_opened_once(setup, monkeypatch) -> None:
    from mo2_vortex_bridge import wabbajack_external
    started, running = [], []
    monkeypatch.setattr(
        wabbajack_external, "subprocess", SimpleNamespace(Popen=lambda args, **_kwargs: started.append(args)))
    monkeypatch.setattr(vortex_direct, "find_running_mod_managers", lambda: running)
    assert not wabbajack_external.mo2_plugin_available(str(setup.target))
    plugin = setup.target / "plugins" / "mo2_collection_installer"
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_bytes(b"")
    assert wabbajack_external.mo2_plugin_available(str(setup.target))
    wabbajack_external.start_mo2(str(setup.target), LOGGER)
    assert [Path(args[0]).name for args in started] == ["ModOrganizer.exe"]
    running.append("MO2")
    wabbajack_external.start_mo2(str(setup.target), LOGGER)
    assert len(started) == 1


def _vortex_case(tmp_path, choice, installed=("A", "A-2"), archives=False):
    downloads, staging = tmp_path / "downloads", tmp_path / "staging"
    source = tmp_path / "MO2" / "mods" / "A"
    for folder in (downloads, staging, source):
        folder.mkdir(parents=True)
    (source / "x.esp").write_bytes(b"x")
    (downloads / "A.zip").write_bytes(_zip({"x.esp": b"x"}))
    mods = {}
    for key in installed:
        (staging / key).mkdir()
        mods[key] = {"id": key, "state": "installed", "type": "", "installationPath": key,
                     "attributes": {"name": key, "modId": 1, "fileId": 1, "version": "1.0"}}
    record = {"id": "A", "name": "A", "version": "1.0", "archive": {"fileName": "A.zip"},
              "identifiers": {"nexusModId": 1, "nexusFileId": 1}, "extensions": {"mo2": {"sourceFolderName": "A"}}}
    _patch, report, _folders, new_mods = vortex_direct._prepare_mod_entries(
        manifest={"source": {"manager": "mo2"}, "game": {"domain": "skyrimse"}, "mods": [record],
                  "profiles": [{"name": "Main", "mods": [{"modRef": "A", "enabled": True, "priority": 0}]}],
                  "extensions": {"transferSelection": {"profile_membership": True}}},
        source_root=tmp_path / "MO2", target_state={"settings": {}, "persistent": {"mods": {"skyrimse": mods}}},
        game_id="skyrimse", staging_root=staging, target_profile_name="Imported", use_hardlinks=False, logger=LOGGER,
        include_mod_rules=False, include_mod_files=True, defer_profile_activation=True, target_user_data_root=tmp_path,
        matching_rows=ROWS, source_download_directory=downloads, archive_file_installer=archives,
        target_choices=choice)
    return report, new_mods


def test_vortex_import_follows_the_decision_of_the_check(tmp_path) -> None:
    _report, new_mods = _vortex_case(tmp_path / "1", {"A": None}, installed=("A",))
    assert len(new_mods) == 1 and "A" not in new_mods, "a separate variant beside the installed mod"
    report, new_mods = _vortex_case(tmp_path / "2", {"A": "A-2"})
    assert set(new_mods) <= {"A-2"}, "only the record of the installed mod may be updated"
    assert [row["target"]["storageKey"] for row in report["modMappingTable"]] == ["A-2"]
    report, new_mods = _vortex_case(tmp_path / "3", {"A": None}, installed=("A",), archives=frozenset({"A"}))
    assert [job["sourceModRef"] for job in report["archiveInstallQueueJobs"]] == ["A"] and not new_mods


def test_vortex_check_compares_the_files_of_all_matching_mods(setup, monkeypatch) -> None:
    root = setup.root / "Vortex"
    staging = root / "skyrimse" / "mods"
    mods = {}
    for key, content in (("Bare-old", b"high"), ("Bare-new", b"low!"), ("Unreadable", b"other")):
        (staging / key).mkdir(parents=True)
        (staging / key / ("u.esp" if key == "Unreadable" else "x.esp")).write_bytes(content)
        number = 5 if key == "Unreadable" else 4
        mods[key] = {"id": key, "state": "installed", "type": "", "installationPath": key, "attributes": {
            "name": key, "modId": number, "fileId": number * 10, "version": "1.0"}}
    state = {"persistent": {"mods": {"skyrimse": mods}, "downloads": {"files": {}}},
             "settings": {"mods": {"installPath": {"skyrimse": str(staging)}}}}
    monkeypatch.setattr(vortex_direct, "ensure_mod_managers_closed", lambda **_kwargs: None)
    monkeypatch.setattr(vortex_direct, "clear_stale_vortex_leveldb_lock", lambda *_a, **_k: None)
    monkeypatch.setattr(vortex_direct, "load_vortex_leveldb_state", lambda *_a, **_k: state)

    def plan_for(target):
        args = [str(root), "skyrimse", "New", "", True, "", ROWS, False, dict(collection_gui.DEFAULT_SELECTION)]
        plan = wabbajack_plan.build_plan(setup.file, "Main", setup.downloads, [], target, args, LOGGER)
        return plan, {mod.folder: mod for mod in plan.mods}
    plan, found = plan_for("vortex_profile")
    assert (plan.way(found["Bare"]), found["Bare"].target_key) == ("skip", "Bare-new"), "the mod with the same files"
    assert (plan.way(found["Unreadable"]), found["Unreadable"].unproven) == ("variant", True)
    manifest = {"mods": [{"id": name, "extensions": {"mo2": {"sourceFolderName": name}}} for name in found]}
    choices = wabbajack_plan.target_choices(plan, manifest)
    assert choices == {"Bare": "Bare-new", "Unreadable": None}

    records = [{"id": name, "name": name} for name in choices]
    needed = vortex_direct.plan_collection_vortex_mod_file_refs(
        {"game": {"domain": "skyrimse"}, "mods": records, "source": {"manager": "mo2"}},
        [{"modRef": name} for name in choices], root, "skyrimse", LOGGER, matching_rows=ROWS, target_choices=choices)
    assert needed == {"Unreadable"}

    plan, found = plan_for("vortex_collection")
    assert plan.way(found["Unreadable"]) == "skip", "a native Collection keeps the installed mod"


# ---- FOMOD choices worked out from the list and the archive ----
def _recoverable(setup, *names: str, kind: str = "FromArchive") -> None:
    """Add mods with FOMOD but without FOMOD Plus data; option Low is installed."""
    builder = setup.builder
    for name in names:
        builder.mod(name, {**FOMOD_FILES, "name.txt": name.encode()}, {"x.esp": "low/x.esp"}, kind=kind)
        (setup.downloads / f"{name}.zip").write_bytes(builder.files[f"{name}.zip"])
    main = next(item for item in builder.directives if item["To"] == "profiles\\Main\\modlist.txt")
    data = builder.payloads[main["SourceDataID"]] + "".join(f"+{name}\n" for name in names).encode()
    builder.payloads[main["SourceDataID"]] = data
    main.update(Hash=xxhash64_base64(data), Size=len(data))
    builder.write(setup.file)


def _by_name(plan: WabbajackPlan) -> dict[str, ModPlan]:
    return {mod.folder: mod for mod in plan.mods}


def _forget_failures() -> None:
    from mo2_vortex_bridge import wabbajack_fomod
    wabbajack_fomod._tried.clear()


def test_missing_choices_come_from_the_file_assignments(setup, monkeypatch) -> None:
    from mo2_vortex_bridge import wabbajack_fomod
    _recoverable(setup, "Derived")
    original = setup.file.read_bytes()
    plan = _plan(setup)
    mod = _by_name(plan)["Derived"]
    assert (mod.fomod, plan.way(mod), mod.recovered) == ("complete", "files", True)
    assert [(row["groupName"], row["selectedPlugins"]) for row in mod.selections] == [("Core", ["Low"])]
    assert _ways(plan)["Bare"] == ("missing", "files"), "nobody knows if the page was shown, so nothing is guessed"
    assert not _by_name(plan)["Known"].recovered, "the data of the list comes first"
    assert setup.file.read_bytes() == original

    # The stored result is enough, also without the archive.
    _forget_failures()
    (setup.downloads / "Derived.zip").unlink()
    calls = []
    real = wabbajack_fomod.choices_from_list
    monkeypatch.setattr(wabbajack_fomod, "choices_from_list",
                        lambda files, archive, *rest: calls.append(archive["name"]) or real(files, archive, *rest))
    assert _by_name(_plan(setup))["Derived"].recovered
    _plan(setup)
    assert calls == ["Bare.zip"], "an unclear mod is tried once"


def test_choices_wait_for_the_real_archive(setup) -> None:
    _recoverable(setup, "Derived")
    archive = setup.downloads / "Derived.zip"
    data = archive.read_bytes()
    archive.write_bytes(data.replace(b"Derived", b"derived"))  # same size, other file
    assert not _by_name(_plan(setup))["Derived"].recovered
    archive.write_bytes(data)
    assert _by_name(_plan(setup))["Derived"].recovered


def test_recovered_choices_are_compared_with_installed_mods(setup) -> None:
    _recoverable(setup, "Equal", "Different")
    # FOMOD Plus lists only options that the user deselected by hand.
    _installed(setup.target, "Equal", 10, {"x.esp": b"low!"}, _choice("Low", "High").replace('["High"]', "[]"))
    _installed(setup.target, "Different", 11, {"x.esp": b"high"}, _choice("High", "Low"))
    for name in ("Equal", "Different"):  # the archives prove that the installers are the same
        shutil.copy(setup.downloads / f"{name}.zip", setup.target / "downloads")
        meta = setup.target / "mods" / name / "meta.ini"
        meta.write_text(meta.read_text(encoding="utf-8").replace(
            "[General]\n", f"[General]\ninstallationFile={name}.zip\n"), encoding="utf-8")
    plan = _plan(setup)
    mods = _by_name(plan)
    assert (plan.way(mods["Equal"]), mods["Equal"].same_choice) == ("skip", True)
    assert (plan.way(mods["Different"]), mods["Different"].same_choice) == ("variant", False)


def test_deselected_options_count_only_between_unproven_installers() -> None:
    from mo2_vortex_bridge.fomod_matching import compare_fomod_selections

    def record(selected, deselected, digest="a" * 64):
        identity = {"moduleConfigSha256": digest, "moduleConfigIdentityState": "verified"} if digest else {}
        return {"installerType": "fomod", "selectionState": "known", **identity, "selections": [{
            "stepName": "S", "groupName": "G", "selectedPlugins": selected, "deselectedPlugins": deselected}]}
    assert compare_fomod_selections(record(["A"], ["B"]), record(["A"], [])) == "match"
    assert compare_fomod_selections(record(["A"], ["B"]), record(["B"], [])) == "mismatch"
    assert compare_fomod_selections(record(["A"], ["B"]), record(["A"], [], "b" * 64)) == "mismatch"
    assert compare_fomod_selections(record(["A"], ["B"], ""), record(["A"], [], "")) == "mismatch"


def test_files_of_the_author_do_not_hide_the_choice(setup) -> None:
    """Patched and added files belong to the list, so its files are installed."""
    _recoverable(setup, "Fixed", kind="PatchedFromArchive")
    _recoverable(setup, "Added")
    setup.builder.inline("mods\\Added\\notes.ini", b"written by the author")
    setup.builder.write(setup.file)
    plan = _plan(setup)
    for name in ("Fixed", "Added"):
        mod = _by_name(plan)[name]
        assert (mod.recovered, mod.fomod, plan.way(mod)) == (True, "complete", "files"), name


@pytest.mark.parametrize("selected", ["exact", "unknown_member", "outside"])
def test_assignments_are_checked(tmp_path, selected) -> None:
    from mo2_vortex_bridge.wabbajack_fomod import choices_from_list
    archive = tmp_path / "a.zip"
    archive.write_bytes(_zip({f"Top Folder/{name}": data for name, data in FOMOD_FILES.items()}))
    member = "top folder\\HIGH\\x.esp" if selected != "unknown_member" else "Top Folder\\none\\x.esp"
    target = "mods\\M\\x.esp" if selected != "outside" else "mods\\M\\..\\..\\x.esp"
    answer = choices_from_list(
        [{"$type": "FromArchive", "To": target, "ArchiveHashPath": ["h", member]}],
        {"path": str(archive), "hash": "h", "name": "a.zip"}, LOGGER)
    if selected == "exact":
        assert answer is not None and answer[1] is True
        assert answer[0]["selections"][0]["selectedPlugins"] == ["High"]
    else:
        assert answer is None
    assert sorted(path.name for path in tmp_path.iterdir()) == ["a.zip"]


def test_choices_from_a_7z_archive(tmp_path) -> None:
    import subprocess

    from mo2_vortex_bridge.vortex_files import _find_seven_zip_executable
    from mo2_vortex_bridge.wabbajack_fomod import choices_from_list
    program = _find_seven_zip_executable()
    if not program:
        pytest.skip("7-Zip is not installed")
    for name, data in FOMOD_FILES.items():
        path = tmp_path / "in" / "Top" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    subprocess.run([program, "a", str(tmp_path / "a.7z"), "Top"], cwd=tmp_path / "in", check=True, capture_output=True)
    answer = choices_from_list(
        [{"$type": "FromArchive", "To": "mods\\M\\X.esp", "ArchiveHashPath": ["h", "Top\\low\\x.esp"]}],
        {"path": str(tmp_path / "a.7z"), "hash": "h", "name": "a.7z"}, LOGGER)
    assert answer is not None and answer[0]["selections"][0]["selectedPlugins"] == ["Low"]


@pytest.mark.parametrize("window", [False, True])
def test_import_writes_the_recovered_choices(setup, monkeypatch, external, window) -> None:
    _recoverable(setup, "Fixed", kind="PatchedFromArchive")
    archive = setup.downloads / "Fixed.zip"
    data = archive.read_bytes()
    archive.unlink()  # Wabbajack downloads it, so the choices are not known at the start
    record, step = _importer(setup, monkeypatch, external, window)
    row = {**record, "profileName": "Main"}
    plan = step(row, None)["pendingManualDownloads"]
    assert not _by_name(plan)["Fixed"].recovered
    archive.write_bytes(data)
    if window:
        external.module.start_wabbajack(plan, str(external.root / "Wabbajack.exe"), "List", LOGGER)
        _install(Path(external.started[0][1]), setup.target / "MMT Wabbajack Downloads" / "install", setup.downloads)
    plan = step(row, plan)["pendingManualDownloads"]
    assert _by_name(plan)["Fixed"].recovered
    plan.confirmed = True
    step(row, plan)
    folder = setup.target / "mods" / "Fixed"
    assert (folder / "x.esp").read_bytes() == b"low!"
    from mo2_vortex_bridge.companion import _read_ini
    from mo2_vortex_bridge.fomod_reconstruction import fomod_plus_meta_record
    values = {key.replace("%20", " "): value for key, value in _read_ini(folder / "meta.ini")["Plugins"].items()}
    stored = fomod_plus_meta_record(values["fomod plus\\fomod"])
    assert [row["selectedPlugins"] for row in stored["selections"]] == [["Low"]]


def test_check_window_names_recovered_choices(setup) -> None:
    from mo2_vortex_bridge.wabbajack_downloads_ui import fomod_state_text, recovery_note
    _recoverable(setup, "Derived")
    (setup.downloads / "Unreadable.zip").unlink()
    mods = _by_name(_plan(setup))
    assert (fomod_state_text(mods["Derived"].fomod_state, str), recovery_note(mods["Derived"])) == (
        "Wabbajack FOMOD", "wj_plan_text_recovered")
    assert fomod_state_text(mods["Bare"].fomod_state, str) == "wj_plan_fomod_missing"
    assert recovery_note(mods["Unreadable"]) == "wj_plan_text_recover_later"
    assert (recovery_note(mods["Bare"]), recovery_note(mods["Known"]), recovery_note(mods["Plain"])) == (
        "", "wj_plan_text_confirmed", "")


@pytest.mark.parametrize("mod, blocked", [("Plain", True), ("Foreign", False)])
def test_missing_program_is_reported_before_the_downloads(setup, monkeypatch, external, mod, blocked) -> None:
    """Only if the chosen profile needs a step that MMT cannot do itself."""
    archive = setup.builder.archives["Plain.zip"]
    setup.builder.directives.append({
        "$type": "TransformedTexture", "To": f"mods\\{mod}\\t.dds", "Hash": "x", "Size": 1,
        "ArchiveHashPath": [archive["Hash"], "t.dds"]})
    setup.builder.write(setup.file)
    record, step = _importer(setup, monkeypatch, external)
    record = {**record, "profileName": "Main"}
    if blocked:
        with pytest.raises(RuntimeError, match="wj_cli_missing_warning"):
            step(record, None)
    else:
        assert step(record, None)["pendingManualDownloads"].mods
    assert not list((setup.root / "originals").glob("*.check.*"))


def test_a_mod_without_ids_is_found_again_by_its_files(setup) -> None:
    setup.builder.inline("mods\\Notes\\notes.txt", b"made by the author")
    setup.builder.inline("profiles\\Third\\modlist.txt", b"+Notes\n")
    setup.builder.write(setup.file)
    assert _ways(_plan(setup, profile="Third")) == {"Notes": ("none", "files")}
    folder = setup.target / "mods" / "Notes"
    folder.mkdir()
    (folder / "meta.ini").write_text("[General]\n", encoding="utf-8")
    (folder / "notes.txt").write_bytes(b"made by the author")
    plan = _plan(setup, profile="Third")
    assert _ways(plan) == {"Notes": ("none", "skip")}
    manifest = {"mods": [{"id": "ref", "extensions": {"mo2": {"sourceFolderName": "Notes"}}}]}
    assert wabbajack_plan.target_choices(plan, manifest) == {"ref": "Notes"}
    for name, data in (("notes.txt", b"changed by the user"), ("more.txt", b"another file")):
        (folder / "notes.txt").write_bytes(b"made by the author")
        (folder / name).write_bytes(data)
        assert _ways(_plan(setup, profile="Third")) == {"Notes": ("none", "files")}


def test_only_imported_mods_with_an_open_choice_are_reported(setup) -> None:
    from mo2_vortex_bridge.collection_transfer import inspect_wabbajack_local_fomod_inputs

    profile = setup.root / "install" / "profiles" / "Main"
    profile.mkdir(parents=True)
    (setup.root / "install" / "mods").mkdir()
    (profile / "modlist.txt").write_text("-Disabled\n+Plain\n+Bare\n", encoding="utf-8")
    empty = setup.root / "empty"
    empty.mkdir()

    def names(**options) -> tuple[list[str], list[str]]:
        report = inspect_wabbajack_local_fomod_inputs(
            setup.file, setup.root / "install", empty, profile, LOGGER, **options)
        return ([item["modName"] for item in report["entries"]], [item["modName"] for item in report["localInputGaps"]])
    # "Foreign" belongs to another profile of the list.
    assert names() == (["Bare", "Plain"], ["Bare", "Plain"])
    mods = _by_name(_plan(setup))
    assert {name for name, mod in mods.items() if mod.choice_open} == {"Bare", "Unreadable"}
    assert names(mods=["Plain", "Bare"], open_choices=["Bare"]) == (["Bare", "Plain"], ["Bare"])


def test_exported_json_brings_the_choices_to_the_import(setup, monkeypatch) -> None:
    """Nothing was checked before the export; the import tab gets only the JSON."""
    from mo2_vortex_bridge.bundle import read_bundle_contents

    _recoverable(setup, "Same", "Different", "Absent")
    for name, data in (("Same", b"low!"), ("Different", b"high")):
        number = list(setup.builder.archives).index(f"{name}.zip") + 1
        _installed(setup.target, name, number, {"x.esp": data})
        meta = setup.target / "mods" / name / "meta.ini"
        meta.write_text(meta.read_text(encoding="utf-8").replace(
            "version=1.0\n", f"version=1.0\ninstallationFile={name}.zip\n"), encoding="utf-8")
    for name in ("Same", "Different", "Absent"):
        shutil.copy2(setup.downloads / f"{name}.zip", setup.target / "downloads")
    panel = CollectionTransferPanel.__new__(CollectionTransferPanel)
    panel._t = lambda key, **_values: key
    panel._request_worker_archive_preflight = lambda _plan: True
    context = SimpleNamespace(logger=LOGGER, progress=lambda *_args: None, check_cancelled=lambda: None,
                              cancel_event=threading.Event())
    empty = setup.root / "empty"
    exported = panel._wabbajack_metadata_export_finalize_worker(context, {
        "record": {}, "originalPath": str(setup.file), "output": str(setup.root / "list.json"),
        "downloadsRoot": str(empty), "archiveFolders": [str(setup.downloads)]}, "Main")["metadataExport"]
    assert not empty.exists(), "the export copies no archives"
    assert (exported["fomodStates"]["list"], exported["fomodStates"]["both"]) == (3, 1)
    manifest, _extras = read_bundle_contents(Path(exported["output"]))
    choices = {item["name"]: item["fomod"]["selections"][0]["selectedPlugins"] for item in manifest["mods"]
               if item.get("fomod") and item["extensions"]["wabbajack"].get("profileMember")}
    assert {name: choices[name] for name in ("Same", "Different", "Absent", "Known")} == {
        "Same": ["Low"], "Different": ["Low"], "Absent": ["Low"], "Known": ["High"]}

    monkeypatch.setenv("APPDATA", str(setup.root / "another PC"))
    base = "mo2_vortex_bridge."
    monkeypatch.setattr(base + "vortex_direct.ensure_mod_managers_closed", lambda **_kwargs: None)
    monkeypatch.setattr(base + "backup_manager.new_pre_transfer_backup_path", lambda _name: setup.root / "b.mvtbackup")

    def run(profile: str, installer: bool) -> dict:
        return panel._import_bundle_worker(
            context, exported["output"], "mo2", str(setup.target), profile, "", False, ROWS, True,
            {**collection_gui.DEFAULT_SELECTION, "mvtb_archive_file_installer": installer})
    run("Metadata", False)
    assert '"plugins":["Low"]' in (setup.target / "mods" / "Same" / "meta.ini").read_text(encoding="utf-8")
    assert '"plugins":["Low"]' not in (setup.target / "mods" / "Different" / "meta.ini").read_text(encoding="utf-8")

    def stop(*_args, **_kwargs):
        raise RuntimeError("MO2 would start")
    monkeypatch.setattr(base + "mo2_archive_installer.launch_mo2_archive_queue", stop)
    with pytest.raises(RuntimeError, match="MO2 would start"):
        run("Archives", True)
    jobs = {}
    for path in setup.target.rglob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8"))
        for job in data.get("jobs", []) if isinstance(data, dict) else []:
            jobs[job["modName"].split(" [FOMOD-")[0]] = (job["modName"], job["fomod"])
    assert "Same" not in jobs, "already installed with these choices"
    assert jobs["Different"][0].startswith("Different [FOMOD-"), "a second variant"
    for name in ("Different", "Absent"):
        assert jobs[name][1]["selections"][0]["selectedPlugins"] == ["Low"]


@pytest.mark.parametrize("snapshot", [True, False])
def test_both_profile_selections_show_their_rows(setup, monkeypatch, snapshot) -> None:
    """A missing helper once left the window of the metadata export empty."""
    import tkinter as tk
    from tkinter import ttk

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    root.withdraw()
    seen = {}

    def answer(dialog) -> None:
        def every(widget):
            yield widget
            for child in widget.winfo_children():
                yield from every(child)
        tree = next(item for item in every(dialog) if isinstance(item, ttk.Treeview))
        for row in tree.get_children():
            seen[tree.item(row, "text")] = dict(zip(tree["columns"], tree.item(row, "values")))
        tree.selection_set(tree.get_children()[1])
        next(item for item in every(dialog) if isinstance(item, ttk.Button)
             and str(item["text"]).startswith("wj_use_selected")).invoke()
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self, _window=None: answer(self))
    monkeypatch.setattr(tk.Toplevel, "grab_set", lambda self: None)
    try:
        panel = tk.Frame(root)
        panel._t = lambda key, **_values: key
        for name in ("_choose_from_profiles", "_choose_wabbajack_source_snapshot", "_choose_wabbajack_profile"):
            setattr(panel, name, getattr(CollectionTransferPanel, name).__get__(panel))
        candidates = wabbajack_plan.profile_candidates(setup.file, {}, LOGGER)
        wabbajack_plan.add_fomod_states(setup.file, candidates, setup.downloads, [], "", [{}], LOGGER)
        choose = panel._choose_wabbajack_source_snapshot if snapshot else panel._choose_wabbajack_profile
        assert choose(candidates) == "Other"
    finally:
        root.destroy()
    assert list(seen) == ["Main", "Other"]
    assert (seen["Main"]["active"], seen["Main"]["fomod-both"], seen["Main"]["fomod-missing"]) == ("7", "1", "2")
    assert ("hint" in seen["Main"], "fomod-different" in seen["Main"]) == (snapshot, not snapshot)


def test_exported_json_has_the_real_versions_and_finds_mixed_mods(setup, monkeypatch) -> None:
    """Wabbajack keeps outdated versions in its archive entries; they must not reach MO2."""
    from mo2_vortex_bridge.collection_transfer import export_wabbajack_modlist_as_collection_bundle
    from mo2_vortex_bridge.companion import _read_ini

    builder = setup.builder
    for item in builder.archives.values():
        item["State"]["Version"] = "0.1"
    mixed = next(item for item in builder.directives if item["To"] == "mods\\Wrapped\\w.esp")
    builder.directives.append({**mixed, "To": "mods\\Plain\\w.esp"})  # one file of another archive
    builder.inline("mods\\Notes\\notes.txt", b"made by the author")
    builder.inline("mods\\Notes\\meta.ini", b"[General]\nmodid=0\nversion=\ninstallationFile=\n")
    builder.inline("profiles\\Third\\modlist.txt", b"+Notes\n+Plain\n+Wrapped\n")
    builder.write(setup.file)
    _installed(setup.target, "My Plain", 1, {"a.esp": b"plain"})
    _installed(setup.target, "Wrapped", 2, {"w.esp": b"wrapped"})
    notes = setup.target / "mods" / "Notes"
    notes.mkdir()
    (notes / "meta.ini").write_text("[General]\n", encoding="utf-8")
    (notes / "notes.txt").write_bytes(b"made by the author")

    exported = export_wabbajack_modlist_as_collection_bundle(
        setup.file, setup.root / "list.json", LOGGER, selected_profile_name="Third")
    monkeypatch.setattr("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed", lambda **_kwargs: None)
    panel = CollectionTransferPanel.__new__(CollectionTransferPanel)
    panel._t = lambda key, **_values: key
    context = SimpleNamespace(logger=LOGGER, progress=lambda *_args: None, check_cancelled=lambda: None)
    result = panel._import_bundle_worker(
        context, exported["output"], "mo2", str(setup.target), "New", "", False, ROWS, False,
        dict(collection_gui.DEFAULT_SELECTION))
    assert result["mo2Result"]["unmatchedMods"] == []
    panel._t = lambda key, **_values: {
        "import_complete_message": "{location}|{details}|{logs}",
        "import_mo2_complete_details": "{matched}/{unmatched}"}[key]
    text = panel._format_profile_result(result, "LOGS")
    assert text.startswith(f"{result['mo2Result']['targetProfile']}|3/0") and text.endswith("|LOGS")
    assert "modRef" not in text and len(text) < 1000, "the raw result belongs in the log"
    many = {"mo2Result": {**result["mo2Result"], "unmatchedMods": [{"name": f"Mod {n}"} for n in range(40)]}}
    assert panel._format_profile_result(many, "LOGS").count("\n- ") == 16
    enabled = [line for line in (setup.target / "profiles" / "New" / "modlist.txt").read_text(
        encoding="utf-8").splitlines() if line.startswith("+")]
    assert enabled == ["+Notes", "+My Plain", "+Wrapped"]
    for name in ("My Plain", "Wrapped"):
        assert _read_ini(setup.target / "mods" / name / "meta.ini")["General"]["version"] == "1.0"


def _with_pack_mods(setup) -> SimpleNamespace:
    """Give the list an author with a patch on a mod page and settings in the list file."""
    builder = setup.builder
    builder.mod("Author Patch", {"patch.esp": b"patch"}, {"patch.esp": "patch.esp"})
    builder.archives["Author Patch.zip"]["State"]["Author"] = "Pack Author"
    builder.archives["Plain.zip"]["State"]["Author"] = "Somebody"
    builder.inline("mods\\Author Settings\\SKSE\\a.ini", b"x=1")
    builder.inline("mods\\Patches_separator\\meta.ini", b"[General]\n")
    builder.directives.append({**next(item for item in builder.directives if item["To"] == "mods\\Author Patch\\patch.esp"),
                               "To": "mods\\Known\\patch.esp"})  # one file of the author in a foreign mod
    builder.directives = [item for item in builder.directives if item["To"] != "profiles\\Main\\modlist.txt"]
    builder.inline("profiles\\Main\\modlist.txt",
                   b"+Author Settings\r\n+Author Patch\r\n+Patches_separator\r\n+Known\r\n+Plain\r\n-Disabled\r\n")
    builder.inline("profiles\\Main\\plugins.txt", b"*a.esp\r\n*patch.esp\r\n")
    path = setup.root / "pack" / "pack.wabbajack"
    path.parent.mkdir()
    builder.write(path)
    with zipfile.ZipFile(path) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    document = {**json.loads(entries["modlist"]), "Author": "Pack Author & Friend"}
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in {**entries, "modlist": json.dumps(document).encode()}.items():
            archive.writestr(name, data)
    return SimpleNamespace(file=path, before=path.read_bytes())


def test_pack_mods_are_found_and_can_be_left_out(setup) -> None:
    from mo2_vortex_bridge.collection_transfer import export_wabbajack_modlist_as_collection_bundle
    from mo2_vortex_bridge.wabbajack_pack_mods import list_without_pack_mods

    pack = _with_pack_mods(setup)
    found = {item["name"]: item["packMods"] for item in wabbajack_plan.profile_candidates(pack.file, {}, LOGGER)}
    assert found == {"Main": ["Author Patch", "Author Settings"], "Other": []}

    reduced = list_without_pack_mods(pack.file, LOGGER)
    assert pack.file.read_bytes() == pack.before, "the original list stays unchanged"
    changed = reduced.stat().st_ctime_ns
    assert list_without_pack_mods(pack.file, LOGGER) == reduced and reduced.stat().st_ctime_ns == changed
    document = read_wabbajack_modlist_document(reduced)
    targets = {item["To"] for item in document["Directives"]}
    assert not [item for item in targets if item.startswith("mods\\Author")]
    assert "mods\\Known\\patch.esp" in targets and "Author Patch.zip" in {item["Name"] for item in document["Archives"]}
    with zipfile.ZipFile(reduced) as archive:
        for item in document["Directives"]:
            if item["To"].startswith("profiles\\Main"):
                data = archive.read(item["SourceDataID"])
                assert (item["Size"], item["Hash"]) == (len(data), xxhash64_base64(data))
                if item["To"].endswith("modlist.txt"):
                    assert data == b"+Patches_separator\r\n+Known\r\n+Plain\r\n-Disabled\r\n"
                else:  # Known brings the plugin, too
                    assert data == b"*a.esp\r\n*patch.esp\r\n"
    bundle = setup.root / "reduced.json"
    export_wabbajack_modlist_as_collection_bundle(reduced, bundle, LOGGER, selected_profile_name="Main")
    assert "Author Settings" not in bundle.read_text(encoding="utf-8")


def test_a_list_without_a_readable_profile_is_asked_about_as_a_whole(setup) -> None:
    from mo2_vortex_bridge.wabbajack_pack_mods import list_without_pack_mods, pack_offers

    pack = _with_pack_mods(setup)
    with zipfile.ZipFile(pack.file) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    document = json.loads(entries["modlist"])
    for item in document["Directives"]:
        if item["To"].endswith("modlist.txt"):
            item["Size"] += 5  # some real lists describe their mod order wrongly
    with zipfile.ZipFile(pack.file, "w") as archive:
        for name, data in {**entries, "modlist": json.dumps(document).encode()}.items():
            archive.writestr(name, data)
    candidates = [item for item in wabbajack_plan.profile_candidates(pack.file, {}, LOGGER) if item["activeMods"]]
    assert pack_offers(pack.file, candidates) == [{"name": "", "packMods": ["Author Patch", "Author Settings"]}]
    reduced = list_without_pack_mods(pack.file, LOGGER)
    assert not any(item["activeMods"] for item in wabbajack_plan.profile_candidates(reduced, {}, LOGGER))


def test_merged_plugins_keep_their_sources(setup) -> None:
    from mo2_vortex_bridge.wabbajack_pack_mods import pack_mods

    document = read_wabbajack_modlist_document(_with_pack_mods(setup).file)
    document["Directives"].append({"$type": "MergedPatch", "To": "mods\\Merge\\m.esp", "Sources": [
        {"RelativePath": "mods\\Author Patch\\patch.esp"}]})
    assert pack_mods(document) == ["Author Settings"]


@pytest.mark.parametrize("wanted", [True, False])
def test_the_import_asks_for_pack_mods_and_follows_the_answer(setup, monkeypatch, wanted) -> None:
    pack = _with_pack_mods(setup)
    for name, data in setup.builder.files.items():
        (setup.downloads / name).write_bytes(data)
    monkeypatch.setattr(wabbajack, "original_list_filename", lambda _record: pack.file.name)
    monkeypatch.setattr(wabbajack, "verify_original_list", lambda _record, _path: {})
    panel = CollectionTransferPanel.__new__(CollectionTransferPanel)
    panel.app = SimpleNamespace(project_root=setup.root)
    panel._t = lambda key, **_values: key
    context = SimpleNamespace(logger=LOGGER, progress=lambda *_args: None, check_cancelled=lambda: None,
                              cancel_event=threading.Event())
    args = [str(setup.target), "Imported", _WABBAJACK_MOD_FILES, True, ROWS, False, dict(collection_gui.DEFAULT_SELECTION)]
    request = ({"title": "Pack", "game": "skyrimse", "canInstall": True, "profileName": "Main"}, "mo2",
               {"args": args, "include_mod_files": True}, "", str(pack.file.parent), str(setup.downloads), False)
    result = panel._wabbajack_import_worker(context, *request)
    assert result["pendingPackMods"], "asked although the list has only one profile to choose"

    asked, log = [], []
    monkeypatch.setattr(collection_gui.messagebox, "askyesno", lambda _title, text, **_k: asked.append(text) or wanted)
    panel._append_log = lambda text, *_args: log.append(text)
    assert panel._wabbajack_pack_choice(result["profileCandidates"], "Main") is wanted
    assert len(asked) == 1 and log == ["wj_log_pack_mods_included" if wanted else "wj_log_pack_mods_left_out"]
    plan = panel._wabbajack_import_worker(
        context, {**result["request"][0], "withPackMods": wanted}, *result["request"][1:])["pendingManualDownloads"]
    names = {mod.folder for mod in plan.mods}
    assert ({"Author Patch", "Author Settings"} <= names) is wanted and {"Known", "Plain"} <= names


def test_double_click_on_the_pack_mods_asks_and_elsewhere_accepts(monkeypatch) -> None:
    import tkinter as tk
    from tkinter import ttk

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    seen, asked = {}, []

    def answer(dialog) -> None:
        def every(widget):
            yield widget
            for child in widget.winfo_children():
                yield from every(child)
        dialog.update()
        tree = next(item for item in every(dialog) if isinstance(item, ttk.Treeview))
        seen["columns"] = list(tree["columns"])[:2]

        def click(row: str, column: str) -> None:
            x, y, width, height = tree.bbox(row, column)
            for sequence in ("<Button-1>", "<ButtonRelease-1>", "<Button-1>"):
                tree.event_generate(sequence, x=x + width // 2, y=y + height // 2)
            dialog.update_idletasks()
        click("profile-1", "pack")
        assert not asked, "nothing to ask for zero mods"
        click("profile-0", "pack")
        seen["value"] = tree.set("profile-0", "pack")
        click("profile-0", "active")
    monkeypatch.setattr(tk.Toplevel, "wait_window", lambda self, _window=None: answer(self))
    monkeypatch.setattr(tk.Toplevel, "grab_set", lambda self: None)
    monkeypatch.setattr(collection_gui.messagebox, "askyesno", lambda _title, text, **_k: asked.append(text) and False)
    try:
        panel = tk.Frame(root)
        panel._t = lambda key, **_values: key
        panel._append_log = lambda *_args: None
        for name in ("_choose_from_profiles", "_choose_wabbajack_source_snapshot", "_ask_wabbajack_pack_mods",
                     "_wabbajack_pack_choice"):
            setattr(panel, name, getattr(CollectionTransferPanel, name).__get__(panel))
        candidates = [{"name": "Main", "packMods": ["A", "B"], "activeMods": 5}, {"name": "Other", "packMods": []}]
        assert panel._choose_wabbajack_source_snapshot(candidates) == "Main"
        assert panel._wabbajack_pack_choice(candidates, "Main") is False
        assert panel._wabbajack_pack_choice(candidates, "Other") is True
    finally:
        root.destroy()
    assert seen == {"columns": ["pack", "active"], "value": "2 ✗"} and len(asked) == 1
