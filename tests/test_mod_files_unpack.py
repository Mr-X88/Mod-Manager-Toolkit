# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""The mod files of a Collection come from the original archives first, and are moved, not copied."""
from __future__ import annotations

import hashlib
import logging
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from mo2_vortex_bridge import archive_installer, mod_files_unpack, vortex_direct
from mo2_vortex_bridge.bundle import create_bundle
from mo2_vortex_bridge.collection_gui import _short_result
from mo2_vortex_bridge.collection_transfer import (
    attach_collection_mod_files_archive, extract_collection_mod_files_archive,
)
from mo2_vortex_bridge.companion import _manifest_base
from mo2_vortex_bridge.vortex_files import _find_seven_zip_executable
from mo2_vortex_bridge.worker_runtime import OperationCancelled

LOGGER = logging.getLogger("test.mod-files-unpack")
ARCHIVE = "Mod A-1-1-0.zip"
FILES = {"meshes/a.nif": b"mesh" * 500, "textures/b.dds": b"texture" * 500, "readme.txt": b"readme"}


def _zip(path: Path, files: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return path


def _write(folder: Path, files: dict[str, bytes]) -> Path:
    for name, data in files.items():
        path = folder.joinpath(*name.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return folder


def _read(folder: Path) -> dict[str, bytes]:
    return {path.relative_to(folder).as_posix(): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


@pytest.fixture
def package(tmp_path):
    """A Collection with one mod, exported together with its mod files."""
    source = tmp_path / "source"
    _write(source / "mods" / "Mod A", {**FILES, "meta.ini": b"[General]", "empty.txt": b""})
    manifest = _manifest_base("skyrimspecialedition", "Skyrim Special Edition", "mo2", "Test", "Test package")
    manifest["mods"] = [{"id": "mod-a", "name": "Mod A", "archive": {"fileName": ARCHIVE},
                         "extensions": {"mo2": {"sourceFolderName": "Mod A"}}}]
    manifest["profiles"] = [{"id": "profile", "name": "Test", "manager": "mo2", "gameDomain": "skyrimspecialedition",
                             "mods": [{"modRef": "mod-a", "enabled": True}], "pluginOrder": []}]
    bundle = tmp_path / "collection.json"
    create_bundle(bundle, manifest, logger=LOGGER)
    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value=None):
        packed = attach_collection_mod_files_archive(bundle, "mo2_profile", source, None, "skyrimse", LOGGER)
    return bundle, Path(packed["modFilesArchive"])


def _extract(package, tmp_path, **options):
    (tmp_path / "work").mkdir()
    result = extract_collection_mod_files_archive(
        *package, tmp_path / "work" / "out", LOGGER, download_folders=[tmp_path / "missing", tmp_path / "downloads"],
        **options)
    assert _read(Path(result["modsRoot"]) / "Mod A") == {**FILES, "meta.ini": b"[General]", "empty.txt": b""}
    assert [item.name for item in (tmp_path / "work").iterdir()] == ["out"]  # no temporary files are left
    return result


@pytest.mark.parametrize("prefix", ["", "Data/", "Options/Big [1]/"])
def test_files_come_from_the_original_archive(package, tmp_path, prefix):
    archive = _zip(tmp_path / "downloads" / ARCHIVE, {
        **{prefix + name: data for name, data in FILES.items()}, "other option/meshes/a.nif": b"different"})
    before = archive.read_bytes()

    result = _extract(package, tmp_path)

    assert result["filesFromOriginalArchives"] == len(FILES)
    assert archive.read_bytes() == before


def test_files_of_a_fomod_mod_are_found_by_their_content(package, tmp_path):
    """An installer gives the files other places, and can use a file of the archive twice."""
    _zip(tmp_path / "downloads" / ARCHIVE, {
        "00 core/a_new.nif": FILES["meshes/a.nif"], "01 blue/b.dds": FILES["textures/b.dds"],
        "fomod/ModuleConfig.xml": b"<config/>", "read me.txt": FILES["readme.txt"]})

    assert _extract(package, tmp_path)["filesFromOriginalArchives"] == len(FILES)


def test_one_member_can_become_several_files(tmp_path):
    archive = _zip(tmp_path / "d" / "x.zip", {"one.dds": b"same"})
    size, checksum = 4, zipfile.crc32(b"same")
    done = mod_files_unpack.unpack_from_archives(
        {"M": {"a.dds": (size, checksum), "b/c.dds": (size, checksum)}}, {"M": "X.ZIP"}, [archive.parent],
        tmp_path / "mods", tmp_path / "w", LOGGER, report=lambda done: None)

    assert done == {("M", "a.dds"), ("M", "b/c.dds")}
    assert _read(tmp_path / "mods" / "M") == {"a.dds": b"same", "b/c.dds": b"same"}


@pytest.mark.parametrize("content", ["another version", "damaged", "not an archive", "missing"])
def test_the_mods_zip_is_used_without_a_usable_archive(package, tmp_path, caplog, content):
    path = tmp_path / "downloads" / ARCHIVE
    if content == "another version":
        _zip(path, {name: data + b"2" for name, data in FILES.items()})
    elif content == "damaged":
        _zip(path, FILES)
        data = bytearray(path.read_bytes())
        data[len("meshes/a.nif") + 32] ^= 0xFF
        path.write_bytes(data)
    elif content == "not an archive":
        path.parent.mkdir()
        path.write_bytes(b"no archive")
    with caplog.at_level(logging.INFO):
        result = _extract(package, tmp_path)

    assert result["filesFromOriginalArchives"] == 0
    assert not [record for record in caplog.records if record.levelno > logging.INFO]


def test_cancelling_stops_the_unpacking(package, tmp_path):
    _zip(tmp_path / "downloads" / ARCHIVE, FILES)
    (tmp_path / "work").mkdir()

    def cancel(_done, _total, _label, unit):
        if unit == "archive_extract":
            raise OperationCancelled("user cancelled")

    with pytest.raises(OperationCancelled):
        extract_collection_mod_files_archive(
            *package, tmp_path / "work" / "out", LOGGER, progress_callback=cancel,
            download_folders=[tmp_path / "downloads"])
    assert not (tmp_path / "work" / "a").exists()


@pytest.mark.skipif(not _find_seven_zip_executable(), reason="needs 7-Zip")
def test_several_processes_unpack_the_mods_zip(package, tmp_path, monkeypatch):
    monkeypatch.setattr(mod_files_unpack, "_MIN_ZIP_PART_BYTES", 1)
    monkeypatch.setattr(mod_files_unpack, "_at_once", lambda highest, folder: 2)

    result = _extract(package, tmp_path)

    assert (result["extractionEngine"], result["extractionThreads"]) == ("7zip", 2)


@pytest.mark.skipif(not _find_seven_zip_executable(), reason="needs 7-Zip")
@pytest.mark.parametrize("name", ["meshes/a.nif", "meshes/\u00fcber.nif"])
def test_a_large_zip_gives_the_same_files_with_seven_zip(tmp_path, monkeypatch, name):
    from threading import Event

    monkeypatch.setattr(archive_installer, "_LARGE_ZIP_BYTES", 1)
    archive = _zip(tmp_path / "x.zip", {name: b"mesh", "other.txt": b"no"})
    result = archive_installer._unpack(archive, [name], tmp_path / "out", Event())

    assert _read(tmp_path / "out") == {name: b"mesh"}
    assert result[name].read_bytes() == b"mesh"


def _prepare(tmp_path, *, rows=None, mods=None, files=None, profile="Imported", **options):
    """Import the mod of a package like the Collection import does."""
    archive = _zip(tmp_path / "downloads" / "skyrimse" / ARCHIVE, FILES)
    source = _write(tmp_path / "unpacked" / "mods" / "Mod A", files or {**FILES, "textures/meta.ini": b"x"})
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    for key in mods or {}:
        _write(staging / key, FILES)
    manifest = {
        "source": {"manager": "mo2"}, "game": {"domain": "skyrimse"},
        "profiles": [{"name": profile, "mods": [{"modRef": "mod-a", "enabled": True, "priority": 0}]}],
        "mods": [{"id": "mod-a", "name": "Mod A", "version": "1.0",
                  "archive": {"fileName": ARCHIVE, "sizeBytes": archive.stat().st_size},
                  "extensions": {"mo2": {"sourceFolderName": "Mod A"}}}],
        "extensions": {"transferSelection": {"profile_membership": True, "archive": True, "version": True}},
    }
    state = {"persistent": {"mods": {"skyrimse": mods or {}}, "profiles": {}, "downloads": {"files": rows or {}}},
             "settings": {"downloads": {"path": str(tmp_path / "downloads")}}}
    result = vortex_direct._prepare_mod_entries(
        manifest, source.parent.parent, state, "skyrimse", staging, profile, False, LOGGER,
        include_mod_rules=False, include_mod_files=True, defer_profile_activation=True,
        source_mods_root_override=source.parent, matching_rows=[["name", "version"]],
        target_user_data_root=tmp_path / "vortex", source_archives_omitted_from_package=True,
        source_folder_overrides_by_ref={"mod-a": source}, **options)
    return archive, source, *result


def _finished_row(archive: Path) -> dict:
    digest = hashlib.md5(archive.read_bytes()).hexdigest()
    size = archive.stat().st_size
    return {"state": "finished", "game": ["skyrimse"], "localPath": archive.name, "fileMD5": digest,
            "size": size, "received": size, "modInfo": {"meta": {}}, "urls": []}


def test_unpacked_mod_files_are_moved_into_staging(tmp_path):
    _archive, source, _patch, report, folders, _mods = _prepare(tmp_path, move_source_files=True)

    assert not source.exists()
    assert [_read(folder) for folder in folders] == [FILES]  # without the data of MO2
    assert report["filesCopied"] == len(FILES)


@pytest.mark.parametrize("options", [{}, {"files": {**FILES, "old.esp.mohidden": b"x"}, "move_source_files": True}])
def test_other_mod_files_are_still_copied(tmp_path, options):
    _archive, source, _patch, _report, folders, _mods = _prepare(tmp_path, **options)

    assert source.is_dir()
    assert [_read(folder) for folder in folders] == [FILES]


def test_files_are_copied_if_they_cannot_be_moved(tmp_path):
    with patch.object(vortex_direct, "rename_folder", side_effect=OSError(18, "another drive")):
        _archive, source, _patch, _report, folders, _mods = _prepare(tmp_path, move_source_files=True)

    assert source.is_dir()
    assert [_read(folder) for folder in folders] == [FILES]


def test_an_archive_in_the_vortex_downloads_is_linked_without_reading_it(tmp_path):
    archive = _zip(tmp_path / "downloads" / "skyrimse" / ARCHIVE, FILES)
    rows = {"row": _finished_row(archive)}
    with patch.object(vortex_direct, "_hash_archive_file", side_effect=AssertionError("must not be read")):
        _archive, _source, patched, _report, _folders, mods = _prepare(tmp_path, rows=rows)

    assert [mod["archiveId"] for mod in mods.values()] == ["row"]
    assert patched["persistent"]["downloads"]["files"]["row"]["state"] == "finished"
    assert list(patched["persistent"]["downloads"]["files"]) == ["row"]


def test_an_archive_without_a_row_gets_a_finished_row(tmp_path):
    archive, _source, patched, _report, _folders, mods = _prepare(tmp_path)

    (archive_id, row), = patched["persistent"]["downloads"]["files"].items()
    assert [mod["archiveId"] for mod in mods.values()] == [archive_id]
    assert (row["state"], row["size"]) == ("finished", archive.stat().st_size)
    assert row["fileMD5"] == hashlib.md5(archive.read_bytes()).hexdigest()


def test_a_waiting_download_is_replaced_by_the_finished_one(tmp_path):
    """An earlier version linked the mods with downloads that never end, although the files were there."""
    archive = _zip(tmp_path / "downloads" / "skyrimse" / ARCHIVE, FILES)
    waiting = {"state": "queued", "game": ["skyrimse"], "localPath": ARCHIVE, "size": 0, "received": 0,
               "installed": {"gameId": "skyrimse", "modId": "key"}, "modInfo": {"meta": {}}, "urls": []}
    mod = {"id": "key", "state": "installed", "type": "", "installationPath": "key", "archiveId": "a-waiting",
           "attributes": {"name": "Mod A", "modName": "Mod A", "customFileName": "Mod A", "version": "1.0"}}
    _archive, _source, _patch, _report, _folders, mods = _prepare(
        tmp_path, rows={"a-waiting": waiting, "z-finished": _finished_row(archive)}, mods={"key": mod})

    assert mods["key"]["archiveId"] == "z-finished"


def test_an_archive_of_another_size_is_not_linked(tmp_path):
    with patch.object(vortex_direct, "_find_vortex_download_archive",
                      return_value=(_zip(tmp_path / "other.zip", {"x": b"x"}), "exact_filename")):
        _archive, _source, patched, _report, _folders, _mods = _prepare(tmp_path)

    assert [row["state"] for row in patched["persistent"]["downloads"]["files"].values()] == ["queued"]


@pytest.mark.parametrize("profile, expected", [("Main", 1), (vortex_direct._COLLECTION_IMPORT_PROFILE + "1", 0)])
def test_only_a_real_profile_is_named_to_the_user(tmp_path, caplog, profile, expected):
    with caplog.at_level(logging.INFO):
        _prepare(tmp_path, profile=profile)

    texts = [str(vars(record)) for record in caplog.records]
    assert sum("user_note_select_profile" in text for text in texts) == expected


def test_the_result_in_the_log_is_short():
    result = {"status": "ok", "names": ["a", "b"], "mods": list(range(500)), "byId": {str(i): i for i in range(200)},
              "text": "x" * 9000}

    short = _short_result(result)

    assert (short["status"], short["names"]) == ("ok", ["a", "b"])
    assert short["mods"] == "<500 entries>"
    assert short["byId"] == "<200 entries>"
    assert len(str(short)) < 700
