from __future__ import annotations

import hashlib
import logging
from pathlib import Path

import pytest

from mo2_vortex_bridge.mo2_archive_installer import (
    find_archives_for_records,
    find_mo2_download_archive,
)


def _record(name: str = "ExampleMod-123-1-0.zip") -> dict:
    return {
        "id": "source-mod-ref",
        "name": "Example Mod",
        "archive": {"fileName": name},
        "identifiers": {"nexusModId": "123", "nexusFileId": "456"},
    }


def _archive(downloads: Path, name: str, *, mod_id: str = "123", file_id: str = "456") -> Path:
    path = downloads / name
    path.write_bytes(b"mod archive payload")
    path.with_name(path.name + ".meta").write_text(
        f"[General]\nmodID={mod_id}\nfileID={file_id}\n",
        encoding="utf-8",
    )
    return path


def test_exact_archive_and_mo2_sidecar_identity_resolve_uniquely(tmp_path: Path):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    archive = _archive(downloads, "ExampleMod-123-1-0.zip")

    found = find_mo2_download_archive(downloads, _record(), logging.getLogger("test"))

    assert found == archive.resolve()


def test_filename_match_with_wrong_nexus_file_identity_is_rejected(tmp_path: Path):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    _archive(downloads, "ExampleMod-123-1-0.zip", file_id="999")

    assert find_mo2_download_archive(downloads, _record()) is None


def _in_two_games(downloads: Path, *, same: bool, **archive) -> dict:
    for folder, payload in (("skyrimse", b"mod archive payload"),
                            ("skyrimvr", b"mod archive payload" if same else b"another payload 123")):
        (downloads / folder).mkdir(parents=True)
        _archive(downloads / folder, "ExampleMod-123-1-0.zip").write_bytes(payload)
    record = _record()
    record["archive"].update(archive)
    return record


def test_different_archives_with_one_name_are_rejected(tmp_path: Path, caplog):
    record = _in_two_games(tmp_path, same=False)

    assert find_mo2_download_archive(tmp_path, record, logging.getLogger("test")) is None
    assert "rejected ambiguous" in caplog.text


@pytest.mark.parametrize("archive, options, expected", [
    ({}, {}, "skyrimse"),
    ({}, {"game_id": "skyrimvr"}, "skyrimvr"),
    ({"fileMD5": hashlib.md5(b"mod archive payload").hexdigest()}, {}, "skyrimse"),
])
def test_the_same_archive_in_the_folders_of_two_games_is_no_question(tmp_path: Path, caplog, archive, options, expected):
    record = _in_two_games(tmp_path, same=True, **archive)

    found = find_mo2_download_archive(tmp_path, record, logging.getLogger("test"), **options)

    assert found == (tmp_path / expected / "ExampleMod-123-1-0.zip").resolve()
    assert not [item for item in caplog.records if item.levelno >= logging.WARNING]


def test_checksum_and_size_decide_between_different_archives(tmp_path: Path):
    wanted = hashlib.md5(b"another payload 123").hexdigest()
    record = _in_two_games(tmp_path / "a", same=False, fileMD5=wanted)
    assert find_mo2_download_archive(tmp_path / "a", record).parent.name == "skyrimvr"

    record = _in_two_games(tmp_path / "b", same=True, sizeBytes=5)
    (tmp_path / "b" / "skyrimvr" / "ExampleMod-123-1-0.zip").write_bytes(b"12345")
    assert find_mo2_download_archive(tmp_path / "b", record, game_id="skyrimse").parent.name == "skyrimvr"


def test_a_single_archive_is_not_read(tmp_path: Path, monkeypatch):
    archive = _archive(tmp_path, "ExampleMod-123-1-0.zip")
    record = _record()
    record["archive"]["fileMD5"] = "0" * 32
    monkeypatch.setattr("mo2_vortex_bridge.mo2_archive_installer._md5", lambda _path: pytest.fail("read for nothing"))

    assert find_mo2_download_archive(tmp_path, record) == archive.resolve()


def test_preflight_returns_found_archives_by_source_reference(tmp_path: Path):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    archive = _archive(downloads, "ExampleMod-123-1-0.zip")

    found = find_archives_for_records(downloads, [_record()])

    assert found == {"source-mod-ref": archive.resolve()}


def test_missing_or_unreadable_download_folder_is_non_fatal(tmp_path: Path):
    assert find_mo2_download_archive(tmp_path / "missing", _record()) is None
    assert find_archives_for_records(tmp_path / "missing", [_record()]) == {}
