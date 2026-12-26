"""MMT installs Wabbajack lists itself."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import struct
import zipfile
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError

import pytest

from mo2_vortex_bridge import wabbajack_downloads, wabbajack_fetch
from mo2_vortex_bridge import wabbajack_formats as formats, wabbajack_installer as installer
from mo2_vortex_bridge.wabbajack import xxhash64_base64
from mo2_vortex_bridge.wabbajack_downloads import ManualDownloadsRequired

LOGGER = logging.getLogger("test.wabbajack.builtin")


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    wabbajack_downloads._hash_cache.clear()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))


def _patch(result: bytes, *commands: bytes) -> bytes:
    return (formats.PATCH_MAGIC + b"\x04SHA1" + struct.pack("<i", 20) + hashlib.sha1(result).digest() + b">>>"
            + b"".join(commands))


def _copy(start: int, length: int) -> bytes:
    return b"\x60" + struct.pack("<qq", start, length)


def _data(data: bytes) -> bytes:
    return b"\x80" + struct.pack("<q", len(data)) + data


def _zip(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def _archive(name: str, data: bytes, state: dict | None = None) -> dict:
    return {"Name": name, "Size": len(data), "Hash": xxhash64_base64(data),
            "State": state or {"$type": "HttpDownloader, Wabbajack.Lib", "Url": f"https://files.example/{name}"}}


def _step(kind: str, to: str, data: bytes = b"", path: list[str] | None = None, **values) -> dict:
    item = {"$type": kind, "To": to, "Size": len(data), "Hash": xxhash64_base64(data), **values}
    return {**item, "ArchiveHashPath": path} if path else item


def _list(path: Path, archives: list[dict], steps: list[dict], payloads: dict[str, bytes] | None = None) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("modlist", json.dumps({
            "Name": "L", "GameType": "SkyrimSpecialEdition", "Archives": archives, "Directives": steps}))
        for name, data in (payloads or {}).items():
            archive.writestr(name, data)
    return path


# ---- formats ----
def test_patch_is_applied_and_checked(tmp_path) -> None:
    source, target = tmp_path / "a", tmp_path / "b"
    source.write_bytes(b"0123456789")
    formats.apply_patch(source, _patch(b"234new", _copy(2, 3), _data(b"new")), target)
    assert target.read_bytes() == b"234new"
    for bad in (_patch(b"other", _copy(0, 3)), _patch(b"x", _copy(8, 9)), _patch(b"x", b"\x80\x05"), b"BSDIFF40"):
        with pytest.raises(ValueError):
            formats.apply_patch(source, bad, target)


@pytest.mark.parametrize("version", [formats.OBLIVION, formats.FALLOUT, formats.SKYRIM_SE])
@pytest.mark.parametrize("flags", [0x3, 0x7, 0x103])
def test_game_archive_round_trip(tmp_path, version, flags) -> None:
    contents = {"meshes\\b\\x.nif": b"n" * 500, "meshes\\a.nif": b"", "textures\\Z.dds": os.urandom(300), "sound\\s.wav": b"w"}
    files = []
    for index, (name, data) in enumerate(contents.items()):
        (tmp_path / str(index)).write_bytes(data)
        files.append((name, tmp_path / str(index), index == 0))
    formats.write_bsa(tmp_path / "x.bsa", version, flags, 0, files)
    with (tmp_path / "x.bsa").open("rb") as stream:
        found = {item.name: formats.read_game_archive_member(stream, item)
                 for item in formats.list_game_archive(tmp_path / "x.bsa")}
    assert found == contents


def test_lz4_frame() -> None:
    # "abcd" as literals, then 12 bytes copied from 4 bytes back, then "!"
    block = b"\x48abcd\x04\x00" + b"\x10!"
    frame = b"\x04\x22\x4d\x18\x40\x40\x00" + struct.pack("<I", len(block)) + block + b"\0\0\0\0"
    assert formats.lz4_frame(frame) == b"abcd" * 4 + b"!"
    for bad in (frame[:12], b"xxxx" + frame[4:], frame.replace(b"\x04\x00\x10", b"\x09\x00\x10")):
        with pytest.raises(ValueError):
            formats.lz4_frame(bad)


def test_fast_hash_equals_the_wabbajack_hash(tmp_path) -> None:
    (tmp_path / "d" / "ü").mkdir(parents=True)
    (tmp_path / "d" / "ü" / "A.txt").write_bytes(b"hello")
    result = formats.fast_hashes(tmp_path / "d")
    if result is None:
        pytest.skip("7-Zip with XXH64 is not installed")
    assert result == {"ü/a.txt": xxhash64_base64(b"hello")}
    assert formats.fast_hashes(tmp_path / "d" / "ü" / "A.txt") == {"a.txt": xxhash64_base64(b"hello")}


# ---- installation ----
def _full_list(tmp_path: Path) -> tuple[Path, Path, Path]:
    downloads, game = tmp_path / "downloads", tmp_path / "game"
    downloads.mkdir()
    (game / "Data").mkdir(parents=True)
    (game / "Data" / "Game.esm").write_bytes(b"game file")
    inner = _zip({"deep/f.txt": b"deep"})
    first = _zip({"Data/A.esp": b"plugin a", "same.txt": b"same", "inner.zip": inner})
    (downloads / "renamed.zip").write_bytes(first)
    archives = [_archive("first.zip", first), _archive("Game.esm", b"game file", {
        "$type": "GameFileSourceDownloader, Wabbajack.Lib", "Game": "SkyrimSpecialEdition", "GameFile": "Data\\Game.esm"})]
    one, two = (item["Hash"] for item in archives)
    merged = b"plugin aplugin b"
    steps = [
        _step("FromArchive", "mods\\A\\A.esp", b"plugin a", [one, "data\\a.ESP"]),
        _step("FromArchive", "mods\\A\\one.txt", b"same", [one, "same.txt"]),
        _step("FromArchive", "mods\\A\\two.txt", b"same", [one, "same.txt"]),
        _step("FromArchive", "mods\\A\\deep.txt", b"deep", [one, "inner.zip", "deep\\f.txt"]),
        _step("FromArchive", "mods\\A\\whole.zip", first, [one]),
        _step("PatchedFromArchive", "mods\\B\\B.esp", b"plugin b", [one, "Data\\A.esp"], PatchID="p1"),
        _step("PatchedFromArchive", "mods\\B\\Game.esm", b"game changed", [two], PatchID="p2"),
        _step("FromArchive", "TEMP_BSA_FILES\\7\\t\\x.txt", b"same", [one, "same.txt"]),
        _step("CreateBSA", "mods\\B\\B.bsa", TempID="7", State={
            "$type": "BSAState, Compression.BSA", "Version": 105, "ArchiveFlags": 3, "FileFlags": 0},
            FileStates=[{"$type": "BSAFileState, Compression.BSA", "Path": "t\\x.txt", "FlipCompression": False}]),
        _step("MergedPatch", "mods\\M\\M.esp", merged + b"!", PatchID="p3", Sources=[
            {"RelativePath": "mods\\A\\A.esp"}, {"RelativePath": "mods\\B\\B.esp"}]),
        _step("InlineFile", "profiles\\Main\\modlist.txt", b"other hash", SourceDataID="i1"),
        _step("RemappedInlineFile", "ModOrganizer.ini", SourceDataID="i2"),
    ]
    source = _list(tmp_path / "l.wabbajack", archives, steps, {
        "p1": _patch(b"plugin b", _copy(0, 7), _data(b"b")), "p2": _patch(b"game changed", _copy(0, 5), _data(b"changed")),
        "p3": _patch(merged + b"!", _copy(0, 16), _data(b"!")), "i1": b"+B\n+A\n",
        "i2": b"[General]\r\ngamePath={--||GAME_PATH_MAGIC_DOUBLE_BACK||--}\r\n[Settings]\r\ndownload_directory=x\r\n"})
    return source, downloads, game


def test_every_step_is_installed(tmp_path) -> None:
    source, downloads, game = _full_list(tmp_path)
    before = {path: path.read_bytes() for folder in (downloads, game) for path in folder.rglob("*") if path.is_file()}
    install = tmp_path / "install"
    result = installer.install_list(source, install, downloads, LOGGER, game_folder=game)
    read = lambda name: (install / name).read_bytes()
    assert (read("mods/A/A.esp"), read("mods/A/one.txt"), read("mods/A/two.txt")) == (b"plugin a", b"same", b"same")
    assert (read("mods/A/deep.txt"), read("mods/B/B.esp"), read("mods/B/Game.esm")) == (b"deep", b"plugin b", b"game changed")
    assert read("mods/M/M.esp") == b"plugin aplugin b!"
    assert read("mods/A/whole.zip") == (downloads / "renamed.zip").read_bytes()
    assert [item.name for item in formats.list_game_archive(install / "mods/B/B.bsa")] == ["t\\x.txt"]
    ini = read("ModOrganizer.ini").decode()
    assert f"gamePath={str(game).replace(chr(92), chr(92) * 2)}\r\n" in ini
    assert f"download_directory={downloads.as_posix()}\r\n" in ini and "directory=x" not in ini
    assert result["profileName"] == "Main"
    assert sorted(path.name for path in install.iterdir()) == ["ModOrganizer.ini", "mods", "portable.txt", "profiles"]
    assert before == {path: path.read_bytes() for path in before}, "downloads and game are only read"


@pytest.mark.parametrize("target", ["..\\evil.txt", "mods\\..\\..\\evil.txt", "C:\\evil.txt", "mods\\a.txt:stream"])
def test_unsafe_paths_stop_before_anything_is_written(tmp_path, target) -> None:
    source = _list(tmp_path / "l.wabbajack", [], [_step("InlineFile", target, b"x", SourceDataID="i")], {"i": b"x"})
    with pytest.raises(ValueError, match="unsafe path"):
        installer.install_list(source, tmp_path / "install", tmp_path, LOGGER)
    assert not (tmp_path / "install").exists() and not (tmp_path / "evil.txt").exists()


def test_failed_installation_leaves_nothing_behind(tmp_path) -> None:
    data = _zip({"a.txt": b"content"})
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "a.zip").write_bytes(data)
    item = _archive("a.zip", data)
    wrong = {**_step("FromArchive", "mods\\A\\a.txt", b"content", [item["Hash"], "a.txt"]), "Hash": "AAAAAAAAAAA="}
    with pytest.raises(ValueError, match="do not match"):
        installer.install_list(_list(tmp_path / "l.wabbajack", [item], [wrong]), tmp_path / "install", tmp_path / "d", LOGGER)
    absent = _step("FromArchive", "mods\\A\\b.txt", b"", [item["Hash"], "b.txt"])
    with pytest.raises(FileNotFoundError, match="b.txt"):
        installer.install_list(_list(tmp_path / "l2.wabbajack", [item], [absent]), tmp_path / "install", tmp_path / "d", LOGGER)

    def cancel() -> None:
        raise InterruptedError
    with pytest.raises(InterruptedError):
        installer.install_list(_list(tmp_path / "l3.wabbajack", [item], [absent]), tmp_path / "install", tmp_path / "d", LOGGER,
                               check_cancelled=cancel)
    assert not (tmp_path / "install").exists()
    assert (tmp_path / "d" / "a.zip").read_bytes() == data


def test_steps_that_need_the_program_are_named(tmp_path) -> None:
    source = _list(tmp_path / "l.wabbajack", [{"Hash": "h", "Name": "x.ba2"}], [
        _step("TransformedTexture", "a.dds", path=["h", "a.dds"]), _step("PatchedFromArchive", "b", path=["h"], PatchID="p"),
        _step("CreateBSA", "c.ba2", State={"$type": "BA2State, Compression.BSA"}), _step("NewKind", "d")], {"p": b"BSDIFF40"})
    assert installer.unsupported_steps(source) == [
        "BA2 textures (1)", "CreateBSA BA2State (1)", "NewKind (1)", "TransformedTexture (1)", "old patch format (1)"]
    with pytest.raises(installer.UnsupportedListError):
        installer.install_list(source, tmp_path / "install", tmp_path, LOGGER)


# ---- downloads ----
def _serve(monkeypatch, answers: dict[str, bytes]) -> list:
    seen = []

    def open_url(request, timeout):
        seen.append(request)
        if request.full_url not in answers:
            raise HTTPError(request.full_url, 404, "missing", Message(), io.BytesIO())
        return io.BytesIO(answers[request.full_url])
    monkeypatch.setattr(wabbajack_fetch, "urlopen", open_url)
    monkeypatch.setattr(wabbajack_fetch.time, "sleep", lambda _seconds: None)
    return seen


def test_downloads_are_verified_and_failures_go_to_the_list(tmp_path, monkeypatch) -> None:
    good, wrong = _archive("good.zip", b"good"), _archive("wrong.zip", b"right")
    good["State"]["Headers"] = ["Referer: https://files.example/", "Host: evil.example"]
    seen = _serve(monkeypatch, {"https://files.example/good.zip": b"good", "https://files.example/wrong.zip": b"wrOng"})
    with pytest.raises(ManualDownloadsRequired) as caught:
        wabbajack_fetch.fetch_archives([good, wrong, _archive("gone.zip", b"gone")], tmp_path / "d", LOGGER)
    assert set(caught.value.links) == {"wrong.zip", "gone.zip"}
    assert [path.name for path in (tmp_path / "d").iterdir()] == ["good.zip"]
    headers = {name.casefold(): value for name, value in next(
        item for item in seen if item.full_url.endswith("good.zip")).header_items()}
    assert headers["referer"] == "https://files.example/" and "host" not in headers
    seen.clear()
    assert wabbajack_fetch.fetch_archives([good], tmp_path / "d", LOGGER) == 0 and not seen


def test_nexus_files_are_listed_and_not_requested(tmp_path, monkeypatch) -> None:
    item = _archive("n.zip", b"nexus", {"$type": "NexusDownloader, Wabbajack.Lib", "GameName": "SkyrimSpecialEdition",
                                        "ModID": 12, "FileID": 34})
    seen = _serve(monkeypatch, {})
    with pytest.raises(ManualDownloadsRequired) as caught:
        wabbajack_fetch.fetch_archives([item], tmp_path / "d", LOGGER)
    assert "nexusmods.com" in caught.value.links["n.zip"] and not seen
    assert not list((tmp_path / "d").iterdir())
