# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import io
import json
import logging
import subprocess
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from mo2_vortex_bridge.bundle import create_bundle, read_bundle_contents
from mo2_vortex_bridge.companion import _manifest_base
from mo2_vortex_bridge.collection_transfer import (
    attach_collection_mod_files_archive,
    extract_collection_mod_files_archive,
    _collection_7zip_thread_count,
    CollectionTransferError,
    _run_collection_7zip_archive,
    _collection_7zip_member_from_log_line,
)
from mo2_vortex_bridge.worker_runtime import OperationCancelled

LOGGER = logging.getLogger("test.collection-7zip")
LOGGER.addHandler(logging.NullHandler())


def _test_manifest() -> dict:
    manifest = _manifest_base(
        "skyrimspecialedition", "Skyrim Special Edition", "mo2", "Test", "Test package"
    )
    manifest["mods"] = [{"id": "mod-a", "name": "Mod A",
                          "extensions": {"mo2": {"sourceFolderName": "Mod A"}}}]
    manifest["profiles"] = [{"id": "profile", "name": "Test", "manager": "mo2",
                             "gameDomain": "skyrimspecialedition",
                             "mods": [{"modRef": "mod-a", "enabled": True}], "pluginOrder": []}]
    manifest["extensions"] = {"transferSelection": {"dependencies": False, "fomod": False}}
    return manifest


class _FakeSevenZipProcess:
    """Small 7-Zip stand-in that creates the requested ZIP from its UTF-8 list file."""

    def __init__(self, command, *, cwd, **_kwargs):
        self.command = command
        self.cwd = Path(cwd)
        self.return_code = 0
        self.stdout = io.BytesIO(b"  0%\r  45%\r 100%\r")
        if command[1] == "rn":
            self._rename_root(Path(command[-4]), command[-2], command[-1])
            return
        archive_path = Path(command[-2])
        list_path = Path(command[-1][1:])
        entries = list_path.read_text(encoding="utf-8").splitlines()
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
            for entry in entries:
                archive.write(self.cwd / Path(entry), arcname=entry)

    @staticmethod
    def _rename_root(archive_path, old, new):
        with zipfile.ZipFile(archive_path) as archive:
            content = {item.filename: archive.read(item) for item in archive.infolist()}
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, data in content.items():
                first, _separator, rest = name.partition("/")
                archive.writestr(f"{new if first == old else first}/{rest}", data)

    @property
    def returncode(self):
        return self.return_code

    def communicate(self, timeout=None):
        return b"", None

    def poll(self):
        return self.return_code

    def wait(self, timeout=None):
        return self.return_code

    def terminate(self):
        self.return_code = -15

    def kill(self):
        self.return_code = -9


def _create_source(root: Path) -> Path:
    mods = root / "mods" / "Mod A"
    (mods / "meshes").mkdir(parents=True)
    (mods / "meshes" / "über.txt").write_bytes(b"mod payload" * 100)
    (mods / "readme.txt").write_text("hello", encoding="utf-8")
    return root



def test_7zip_processed_file_log_lines_match_inventory_paths():
    sizes = {
        "mods/mod a/readme.txt": 400,
        "mods/mod a/meshes/uber.txt": 600,
    }
    assert _collection_7zip_member_from_log_line(
        r"+ mods\Mod A\readme.txt", sizes,
    ) == ("mods/mod a/readme.txt", 400)
    assert _collection_7zip_member_from_log_line(
        r"  + mods/Mod A/meshes/uber.txt", sizes,
    ) == ("mods/mod a/meshes/uber.txt", 600)
    # Some Windows builds report the full path instead of the relative path
    # that was supplied in the list file.
    assert _collection_7zip_member_from_log_line(
        r"+ C:\Users\Test\AppData\Local\Temp\mvtb\mods\Mod A\readme.txt", sizes,
    ) == ("mods/mod a/readme.txt", 400)
    assert _collection_7zip_member_from_log_line(
        "\ufeff+  .\\mods\\Mod A\\readme.txt", sizes,
    ) == ("mods/mod a/readme.txt", 400)
    assert _collection_7zip_member_from_log_line(
        r"+ Compressing mods\Mod A\readme.txt", sizes,
    ) == ("mods/mod a/readme.txt", 400)
    assert _collection_7zip_member_from_log_line(
        r"+ skyrimse\Mod A\readme.txt", {"skyrimse/mod a/readme.txt": 400}, "skyrimse",
    ) == ("skyrimse/mod a/readme.txt", 400)
    assert _collection_7zip_member_from_log_line(" 57%", sizes) is None
    assert _collection_7zip_member_from_log_line(
        "+ mods\\Mod A\\other.txt", sizes,
    ) is None


def test_7zip_processed_files_drive_live_byte_and_file_progress(tmp_path):
    import time

    updates = []
    launch = {}

    class DelayedOutput:
        def __init__(self):
            self.chunks = [
                b"27429M 1 Scan mods\\Mod A\\readme.txt\r",
                b"+ mods\\Mod A\\readme.txt\r",
                b" 25%\r",
                b"+ mods\\Mod A\\meshes\\uber.txt\r",
            ]
            self.index = 0
            self.eof = False

        def read1(self, _size):
            time.sleep(0.80)
            if self.index >= len(self.chunks):
                self.eof = True
                return b""
            chunk = self.chunks[self.index]
            self.index += 1
            return chunk

        def close(self):
            pass

    class LiveProcess:
        def __init__(self, command, **kwargs):
            launch["command"] = command
            launch["kwargs"] = kwargs
            self.stdout = DelayedOutput()

        def poll(self):
            return 0 if self.stdout.eof else None

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            self.stdout.eof = True

        def kill(self):
            self.stdout.eof = True

    with patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", LiveProcess):
        _run_collection_7zip_archive(
            "7z.exe", tmp_path / "archive.zip", tmp_path / "files.txt", tmp_path,
            1000, 4,
            lambda current, total, label, unit: updates.append((current, total, label, unit)),
            LOGGER,
            member_sizes={
                "mods/mod a/readme.txt": 400,
                "mods/mod a/meshes/uber.txt": 600,
            },
        )

    assert "-bb1" in launch["command"]
    assert "-bso1" in launch["command"]
    assert "-bsp1" in launch["command"]
    assert "-sccUTF-8" in launch["command"]
    assert launch["kwargs"]["stdin"] is not None
    assert any(
        "scanned 1/2 files" in label
        for _current, _total, label, unit in updates if unit == "archive_create"
    )
    assert any(
        current >= 400 and "1/2 files" in label
        for current, _total, label, unit in updates if unit == "archive_create"
    )
    assert updates[-1][0:2] == (1000, 1000)


def test_7zip_is_primary_and_creates_one_compatible_sidecar(tmp_path):
    root = _create_source(tmp_path)
    bundle = root / "collection.mvtb"
    create_bundle(bundle, _test_manifest(), logger=LOGGER)
    commands = []
    progress_events = []

    def fake_popen(command, **kwargs):
        commands.append((command, kwargs))
        return _FakeSevenZipProcess(command, **kwargs)

    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value="7z.exe"), \
         patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", side_effect=fake_popen):
        result = attach_collection_mod_files_archive(
            bundle, "mo2_profile", root, None, "skyrimspecialedition", LOGGER,
            progress_callback=lambda current, total, label, unit="mod_files": progress_events.append((current, total, label, unit)),
        )

    assert any(event[3] == "archive_create" for event in progress_events)
    assert any(event[3] == "archive_verify" for event in progress_events)
    assert result["archiveEngine"] == "7zip"
    assert result["compressionThreads"] >= 1
    assert len(commands) == 1
    command = commands[0][0]
    assert commands[0][1]["bufsize"] == 8192
    assert "-tzip" in command
    assert "-mm=Deflate" in command
    assert "-mx=1" in command
    assert any(item.startswith("-mmt=") for item in command)
    assert "-mcu=on" in command
    assert "-scsUTF-8" in command

    sidecar = Path(result["modFilesArchive"])
    with zipfile.ZipFile(sidecar, "r") as archive:
        names = {item.filename for item in archive.infolist() if not item.is_dir()}
        assert names == {
            "mods/Mod A/meshes/über.txt",
            "mods/Mod A/readme.txt",
            "collection-mod-files.json",
        }
        index = json.loads(archive.read("collection-mod-files.json"))
        assert index["archiveEngine"] == "7zip"
        assert index["fileChecksumAlgorithm"] == "zip-crc32"
        assert all(item.get("crc32") and not item.get("sha256") for item in index["files"])

    updated, _ = read_bundle_contents(bundle)
    metadata = updated["extensions"]["collectionModFiles"]
    assert metadata["archiveEngine"] == "7zip"
    assert metadata["fileChecksumAlgorithm"] == "zip-crc32"
    assert metadata["sha256"] == result["sha256"]

    extracted = extract_collection_mod_files_archive(
        bundle, sidecar, root / "extracted", LOGGER,
    )
    assert extracted["filesIncluded"] == 2
    assert (root / "extracted" / "mods" / "Mod A" / "meshes" / "über.txt").read_bytes() == b"mod payload" * 100

    selectively_empty = extract_collection_mod_files_archive(
        bundle, sidecar, root / "extracted-none", LOGGER, include_mod_refs=set(),
    )
    assert selectively_empty["filesIncluded"] == 0
    assert selectively_empty["mods"] == []
    assert not (root / "extracted-none" / "mods" / "Mod A").exists()


@pytest.mark.parametrize("needed", [{"mod-a"}, set()])
def test_vortex_profile_import_unpacks_the_mod_files_archive(tmp_path, needed):
    from mo2_vortex_bridge import collection_transfer, vortex_database, vortex_direct

    source = _create_source(tmp_path / "source")
    bundle = tmp_path / "list.mvtb"
    create_bundle(bundle, _test_manifest(), logger=LOGGER)
    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value=None), \
         patch("mo2_vortex_bridge.collection_transfer._collection_mod_folder",
               return_value=(source / "mods" / "Mod A", "Mod A")):
        packed = attach_collection_mod_files_archive(bundle, "mo2_profile", source, {}, "skyrimse", LOGGER)
    target = tmp_path / "vortex"
    target.mkdir()
    seen = []

    def migrate(_bundle, instance, *_args, **_kwargs):
        assert (instance / "profiles").is_dir()
        seen.append({path.name for path in (instance / "mods").rglob("*") if path.is_file()})
        return {"operation": "x", "modsInProfile": 1}

    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value=None), \
         patch.object(collection_transfer, "resolve_vortex_user_data_folder", return_value=target), \
         patch.object(vortex_direct, "plan_collection_vortex_mod_file_refs", return_value=needed), \
         patch.object(vortex_database, "migrate_mo2_profile_to_vortex_direct_db", side_effect=migrate):
        collection_transfer.import_bundle_to_vortex_profile(
            bundle, target, "skyrimse", "New", LOGGER, include_mod_files=True,
            sidecar_path=packed["modFilesArchive"], temporary_parent=tmp_path)
    assert seen == [{"über.txt", "readme.txt"} if needed else set()]


def _vortex_source(root: Path, folder: str = "skyrimse") -> tuple[Path, Path, Path]:
    staging = root / folder
    mod_folder = staging / "Mod A"
    (mod_folder / "meshes").mkdir(parents=True)
    (mod_folder / "meshes" / "über.txt").write_bytes(b"vortex payload" * 50)
    # The same folder name again inside the mod must stay untouched.
    (mod_folder / "skyrimse").mkdir()
    (mod_folder / "skyrimse" / "x.txt").write_text("x", encoding="utf-8")
    manifest = _test_manifest()
    manifest["source"]["manager"] = "vortex"
    bundle = root / "vortex-collection.mvtb"
    create_bundle(bundle, manifest, logger=LOGGER)
    return staging, mod_folder, bundle


def _pack_vortex(root, staging, mod_folder, bundle, seven_zip="7z.exe", **kwargs):
    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value=seven_zip), \
         patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging), \
         patch("mo2_vortex_bridge.collection_transfer._collection_mod_folder",
               return_value=(mod_folder, "Mod A")), \
         patch("os.symlink", side_effect=AssertionError("no link to the mod files may be created")):
        return attach_collection_mod_files_archive(
            bundle, "vortex_profile", root, {}, "skyrimse", LOGGER, **kwargs,
        )


VORTEX_MEMBERS = {
    "mods/Mod A/meshes/über.txt", "mods/Mod A/skyrimse/x.txt", "collection-mod-files.json",
}


def _names(archive_path) -> set[str]:
    with zipfile.ZipFile(archive_path, "r") as archive:
        assert archive.testzip() is None
        return {item.filename for item in archive.infolist() if not item.is_dir()}


def test_7zip_renames_a_staging_root_named_game_id_without_any_link(tmp_path):
    staging, mod_folder, bundle = _vortex_source(tmp_path)
    commands = []

    def fake_popen(command, **kwargs):
        commands.append((command, kwargs))
        return _FakeSevenZipProcess(command, **kwargs)

    with patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", side_effect=fake_popen):
        result = _pack_vortex(tmp_path, staging, mod_folder, bundle)

    assert result["archiveEngine"] == "7zip"
    # Only 7-Zip itself is started, as an argument list and never through cmd.exe.
    assert [command[:2] for command, _kwargs in commands] == [["7z.exe", "a"], ["7z.exe", "rn"]]
    assert Path(commands[0][1]["cwd"]) == staging.parent
    # The archive always uses the portable `mods/` root, never the game ID.
    assert _names(result["modFilesArchive"]) == VORTEX_MEMBERS


@pytest.mark.parametrize("folder", ["skyrimse", "Mods", "My Mods ü", "-odd", "@odd"])
def test_real_7zip_export_from_any_folder_name_leaves_the_source_untouched(tmp_path, folder):
    from mo2_vortex_bridge.vortex_files import _find_seven_zip_executable

    seven_zip = _find_seven_zip_executable()
    if not seven_zip:
        pytest.skip("7-Zip is not installed")
    staging, mod_folder, bundle = _vortex_source(tmp_path, folder)

    def snapshot():
        return {str(path): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
                for path in [staging, *staging.rglob("*")]}

    before = snapshot()
    result = _pack_vortex(tmp_path, staging, mod_folder, bundle, seven_zip)
    assert result["archiveEngine"] == "7zip"
    assert _names(result["modFilesArchive"]) == VORTEX_MEMBERS
    assert snapshot() == before
    assert not [path.name for path in tmp_path.iterdir() if path.name.startswith(".")]


def test_too_little_disk_space_for_the_rename_falls_back_to_python_zip(tmp_path):
    from collections import namedtuple

    staging, mod_folder, bundle = _vortex_source(tmp_path)
    usage = namedtuple("usage", "total used free")(100, 100, 0)
    with patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", _FakeSevenZipProcess), \
         patch("mo2_vortex_bridge.collection_transfer.shutil.disk_usage", return_value=usage):
        result = _pack_vortex(tmp_path, staging, mod_folder, bundle)
    assert result["archiveEngine"] == "python-zipfile"
    assert _names(result["modFilesArchive"]) == VORTEX_MEMBERS


def test_cancel_during_the_rename_stops_7zip_and_removes_temporary_files(tmp_path):
    staging, mod_folder, bundle = _vortex_source(tmp_path)
    renames = []

    class RunningRename:
        returncode = None

        def __init__(self, command):
            Path(command[-4] + ".tmp").write_bytes(b"partial")
            renames.append(self)

        def communicate(self, timeout=None):
            if self.returncode is None:
                raise subprocess.TimeoutExpired("7z", timeout)
            return b"", None

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = -9

    def fake_popen(command, **kwargs):
        return RunningRename(command) if command[1] == "rn" else _FakeSevenZipProcess(command, **kwargs)

    calls = {"count": 0}

    def cancel(_current, _total, _label, _unit="mod_files"):
        if renames:
            calls["count"] += 1
            if calls["count"] >= 3:
                raise OperationCancelled("user cancelled")

    with patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", side_effect=fake_popen):
        with pytest.raises(OperationCancelled):
            _pack_vortex(tmp_path, staging, mod_folder, bundle, progress_callback=cancel)
    assert renames[0].returncode == -9
    assert sorted(path.name for path in tmp_path.iterdir()) == ["skyrimse", "vortex-collection.mvtb"]


def test_7zip_progress_stream_updates_while_process_is_running(tmp_path):
    updates = []
    launch_kwargs = {}

    class StreamingProcess:
        def __init__(self, _command, **kwargs):
            launch_kwargs.update(kwargs)
            self.stdout = io.BytesIO(b"  0%\r  27%\r  71%\r")
            self.poll_count = 0

        def poll(self):
            self.poll_count += 1
            return 0 if self.poll_count >= 5 else None

        def wait(self, timeout=None):
            return 0

        def terminate(self):
            return None

        def kill(self):
            return None

    with patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", StreamingProcess):
        _run_collection_7zip_archive(
            "7z.exe", tmp_path / "archive.zip", tmp_path / "files.txt", tmp_path,
            100, 2,
            lambda current, total, _label, _unit: updates.append((current, total)),
            LOGGER,
        )

    assert launch_kwargs["bufsize"] == 8192
    assert any(0 < current < total for current, total in updates)
    assert updates[-1] == (100, 100)


def test_python_zip_fallback_is_used_when_7zip_is_unavailable(tmp_path):
    root = _create_source(tmp_path)
    bundle = root / "collection.mvtb"
    create_bundle(bundle, _test_manifest(), logger=LOGGER)

    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value=None):
        result = attach_collection_mod_files_archive(
            bundle, "mo2_profile", root, None, "skyrimspecialedition", LOGGER,
        )

    assert result["archiveEngine"] == "python-zipfile"
    assert result["compressionThreads"] == 1
    with zipfile.ZipFile(result["modFilesArchive"], "r") as archive:
        index = json.loads(archive.read("collection-mod-files.json"))
        assert index["archiveEngine"] == "python-zipfile"
        assert index["fileChecksumAlgorithm"] == "sha256"
        assert all(item.get("sha256") for item in index["files"])


def test_python_zip_fallback_is_used_when_7zip_fails(tmp_path):
    root = _create_source(tmp_path)
    bundle = root / "collection.mvtb"
    create_bundle(bundle, _test_manifest(), logger=LOGGER)

    class FailedProcess:
        def __init__(self, *_args, **_kwargs):
            self.stdout = io.BytesIO(b"7-Zip error")

        def poll(self):
            return 2

        def wait(self, timeout=None):
            return 2

        def terminate(self):
            pass

        def kill(self):
            pass

    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value="7z.exe"), \
         patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", FailedProcess):
        result = attach_collection_mod_files_archive(
            bundle, "mo2_profile", root, None, "skyrimspecialedition", LOGGER,
        )

    assert result["archiveEngine"] == "python-zipfile"
    with zipfile.ZipFile(result["modFilesArchive"], "r") as archive:
        assert archive.testzip() is None


def test_7zip_thread_count_respects_cpu_and_memory_limits(monkeypatch):
    monkeypatch.setattr("mo2_vortex_bridge.collection_transfer.os.cpu_count", lambda: 32)
    monkeypatch.setattr(
        "mo2_vortex_bridge.collection_transfer._collection_available_memory_bytes",
        lambda: 1024 * 1024 * 1024,
    )
    # 1 GiB available keeps the 512 MiB reserve; 64 MiB is budgeted per worker.
    assert _collection_7zip_thread_count() == 8


def test_cancel_during_7zip_archive_does_not_fall_back_to_python(tmp_path):
    root = _create_source(tmp_path)
    bundle = root / "collection.mvtb"
    sidecar = root / "collection.mods.zip"
    create_bundle(bundle, _test_manifest(), logger=LOGGER)

    class RunningProcess:
        def __init__(self, *_args, **_kwargs):
            self.stdout = io.BytesIO(b"  50%\r")
            self.terminated = False

        def poll(self):
            return None if not self.terminated else -15

        def wait(self, timeout=None):
            self.terminated = True
            return -15

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.terminated = True

    def cancel(_current, _total, label, unit="mod_files"):
        if unit == "archive_create":
            raise OperationCancelled("user cancelled")

    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value="7z.exe"), \
         patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", RunningProcess):
        with pytest.raises(OperationCancelled):
            attach_collection_mod_files_archive(
                bundle, "mo2_profile", root, None, "skyrimspecialedition", LOGGER,
                progress_callback=cancel,
            )

    assert not sidecar.exists()



class _FakeSevenZipExtractProcess:
    """7-Zip extraction stand-in that honors the exact UTF-8 member list."""

    def __init__(self, command, **_kwargs):
        self.command = command
        self.return_code = 0
        self.stdout = io.BytesIO(b"  0%\r  42%\r  100%\r")
        archive_path = next(Path(arg) for arg in command if str(arg).casefold().endswith(".zip"))
        target_root = Path(next(arg[2:] for arg in command if str(arg).startswith("-o")))
        list_path = Path(next(arg[1:] for arg in command if str(arg).startswith("@")))
        target_root.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive_path, "r") as archive:
            for member in list_path.read_text(encoding="utf-8").splitlines():
                target = target_root.joinpath(*Path(member).parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member, "r") as source, target.open("wb") as output:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        output.write(chunk)

    def poll(self):
        return self.return_code

    def wait(self, timeout=None):
        return self.return_code

    def terminate(self):
        self.return_code = -15

    def kill(self):
        self.return_code = -9


def test_7zip_is_preferred_for_multithreaded_collection_extraction(tmp_path):
    root = _create_source(tmp_path)
    bundle = root / "collection.mvtb"
    create_bundle(bundle, _test_manifest(), logger=LOGGER)
    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value=None):
        packed = attach_collection_mod_files_archive(
            bundle, "mo2_profile", root, None, "skyrimspecialedition", LOGGER,
        )

    commands = []
    progress_events = []

    def fake_popen(command, **kwargs):
        commands.append((list(command), kwargs))
        return _FakeSevenZipExtractProcess(command, **kwargs)

    destination = root / "extracted-sevenzip"
    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value="7z.exe"), \
         patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", side_effect=fake_popen):
        extracted = extract_collection_mod_files_archive(
            bundle, packed["modFilesArchive"], destination, LOGGER,
            progress_callback=lambda current, total, label, unit="mod_files": progress_events.append(
                (current, total, label, unit)
            ),
        )

    assert extracted["extractionEngine"] == "7zip"
    assert extracted["extractionThreads"] >= 1
    assert len(commands) == 1
    command = commands[0][0]
    assert command[1] == "x"
    assert "-tzip" in command
    assert "-bsp1" in command
    assert "-spd" in command
    assert "-scsUTF-8" in command
    assert any(arg.startswith("@") for arg in command)
    assert not (destination / "collection-mod-files.json").exists()
    assert (destination / "mods" / "Mod A" / "readme.txt").read_text(encoding="utf-8") == "hello"
    assert any(event[3] == "archive_extract" for event in progress_events)
    assert progress_events[-1][0] == progress_events[-1][1]


def test_7zip_extraction_is_cancellable_and_removes_member_list(tmp_path):
    root = _create_source(tmp_path)
    bundle = root / "collection.mvtb"
    create_bundle(bundle, _test_manifest(), logger=LOGGER)
    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value=None):
        packed = attach_collection_mod_files_archive(
            bundle, "mo2_profile", root, None, "skyrimspecialedition", LOGGER,
        )

    process_instances = []

    class RunningProcess:
        def __init__(self, command, **_kwargs):
            self.stdout = io.BytesIO(b"")
            self.terminated = False
            self.command = list(command)
            process_instances.append(self)

        def poll(self):
            return -15 if self.terminated else None

        def wait(self, timeout=None):
            self.terminated = True
            return -15

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.terminated = True

    cancel_calls = {"count": 0}

    def cancel():
        cancel_calls["count"] += 1
        # First call occurs while hashing the sidecar; cancel on the extraction
        # worker's next check so the running 7-Zip process must be terminated.
        if cancel_calls["count"] >= 3:
            raise OperationCancelled("user cancelled")

    destination = root / "cancelled-extraction"
    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value="7z.exe"), \
         patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", RunningProcess):
        with pytest.raises(OperationCancelled):
            extract_collection_mod_files_archive(
                bundle, packed["modFilesArchive"], destination, LOGGER,
                cancel_check=cancel,
            )

    assert process_instances and process_instances[0].terminated
    assert not list(root.glob(".mvtb-collection-extract-*.txt"))

def test_extract_reports_a_dedicated_zip_extraction_progress_unit(tmp_path):
    root = _create_source(tmp_path)
    bundle = root / "collection.mvtb"
    create_bundle(bundle, _test_manifest(), logger=LOGGER)
    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value=None):
        packed = attach_collection_mod_files_archive(
            bundle, "mo2_profile", root, None, "skyrimspecialedition", LOGGER,
        )

    events = []
    extract_collection_mod_files_archive(
        bundle, packed["modFilesArchive"], root / "extracted-progress", LOGGER,
        progress_callback=lambda current, total, label, unit="mod_files": events.append((current, total, label, unit)),
    )

    assert events
    assert any(unit == "archive_verify" for _current, _total, _label, unit in events)
    extraction_events = [event for event in events if event[3] == "archive_extract"]
    assert extraction_events
    assert extraction_events[-1][0] == extraction_events[-1][1]


def test_export_does_not_resolve_every_single_file(tmp_path, monkeypatch):
    """237,502 files took more than a minute without any progress or a way to cancel."""
    root = _create_source(tmp_path)
    for number in range(40):
        (root / "mods" / "Mod A" / f"{number}.txt").write_text("x", encoding="utf-8")
    bundle = root / "collection.mvtb"
    create_bundle(bundle, _test_manifest(), logger=LOGGER)
    resolved, resolve = [], Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda self, *args, **kwargs: (
        resolved.append(self.name), resolve(self, *args, **kwargs))[1])
    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value="7z.exe"), \
         patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", _FakeSevenZipProcess):
        result = attach_collection_mod_files_archive(bundle, "mo2_profile", root, None, "skyrimspecialedition", LOGGER)
    assert result["archiveEngine"] == "7zip" and result["filesIncluded"] == 42
    assert not [name for name in resolved if name.endswith(".txt") and name[0].isdigit()]


def test_progress_never_goes_back_before_the_scan_and_shows_the_running_time(tmp_path):
    import time

    updates = []

    class Output:
        chunks = [b"", b"100M 1 Scan mods\\Mod A\\a.txt\r", b" 50%\r"]
        done = False

        def read1(self, _size):
            time.sleep(0.5)
            if not self.chunks:
                self.done = True
                return b""
            return self.chunks.pop(0) or b"7-Zip\n"

        def close(self):
            pass

    class Process:
        def __init__(self, *_args, **_kwargs):
            self.stdout = Output()

        def poll(self):
            return 0 if self.stdout.done else None

        def wait(self, timeout=None):
            return 0

    with patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", Process):
        _run_collection_7zip_archive(
            "7z.exe", tmp_path / "a.zip", tmp_path / "files.txt", tmp_path, 1000, 2,
            lambda current, _total, label, _unit: updates.append((current, label)), LOGGER,
            member_sizes={"mods/mod a/a.txt": 500, "mods/mod a/b.txt": 500})
    amounts = [current for current, _label in updates]
    assert amounts == sorted(amounts) and amounts[0] == 0
    assert " \u00b7 0:00 min" in updates[0][1] and any(" \u00b7 0:01 min" in label for _current, label in updates)


def _archive_of_an_earlier_export(tmp_path):
    """Return a package without mod files and the archive of an earlier export."""
    root = _create_source(tmp_path)
    earlier, later = root / "earlier.mvtb", root / "later.mvtb"
    for bundle in (earlier, later):
        create_bundle(bundle, _test_manifest(), logger=LOGGER)
    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value=None):
        packed = attach_collection_mod_files_archive(earlier, "mo2_profile", root, None, "skyrimspecialedition", LOGGER)
    return root, later, Path(packed["modFilesArchive"])


def _extract(bundle, sidecar, target, **options):
    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value=None):
        return extract_collection_mod_files_archive(bundle, sidecar, target, LOGGER, **options)


def test_archive_of_an_earlier_export_with_the_same_mods_is_used(tmp_path):
    root, bundle, sidecar = _archive_of_an_earlier_export(tmp_path)
    renamed = sidecar.rename(root / "later.mods.zip")
    result = _extract(bundle, renamed, root / "out")
    assert result["filesIncluded"] == 2 and (root / "out/mods/Mod A/readme.txt").is_file()


@pytest.mark.parametrize("change", ["id", "name", "additional"])
def test_archive_of_other_mods_is_refused_with_the_reason(tmp_path, change):
    root, bundle, sidecar = _archive_of_an_earlier_export(tmp_path)
    manifest = _test_manifest()
    if change == "additional":
        manifest["mods"].append({"id": "mod-b", "name": "Mod B"})
    else:
        manifest["mods"][0][change] = "Mod B"
        manifest["profiles"][0]["mods"][0]["modRef"] = manifest["mods"][0]["id"]
    bundle.unlink()
    create_bundle(bundle, manifest, logger=LOGGER)
    with pytest.raises(CollectionTransferError, match="exported without mod files.*Missing: 1 of"):
        _extract(bundle, sidecar, root / "out")
    assert not (root / "out").exists()
    if change == "additional":  # the other mod is already installed in the target
        assert _extract(bundle, sidecar, root / "out", include_mod_refs={"mod-a"})["filesIncluded"] == 2


@pytest.mark.parametrize("real_seven_zip", [False, True])
def test_damaged_or_foreign_archive_without_a_checksum_in_the_package(tmp_path, real_seven_zip):
    from mo2_vortex_bridge.vortex_files import _find_seven_zip_executable

    seven_zip = _find_seven_zip_executable() if real_seven_zip else None
    if real_seven_zip and not seven_zip:
        pytest.skip("7-Zip is not installed")
    root, bundle, sidecar = _archive_of_an_earlier_export(tmp_path)
    (root / "no.zip").write_bytes(b"no zip")
    with zipfile.ZipFile(root / "other.zip", "w") as archive:
        archive.writestr("a.esp", b"x")
    for name in ("no.zip", "other.zip"):
        with pytest.raises(CollectionTransferError, match="not a mod-file archive"):
            _extract(bundle, root / name, root / "out")
    with zipfile.ZipFile(sidecar) as archive:
        info = archive.getinfo("mods/Mod A/readme.txt")
    data = bytearray(sidecar.read_bytes())
    extra = int.from_bytes(data[info.header_offset + 28:info.header_offset + 30], "little")
    data[info.header_offset + 30 + len(info.filename) + extra + info.compress_size // 2] ^= 0xFF
    sidecar.write_bytes(data)
    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value=seven_zip), \
         pytest.raises(CollectionTransferError):
        extract_collection_mod_files_archive(bundle, sidecar, root / "out", LOGGER)
