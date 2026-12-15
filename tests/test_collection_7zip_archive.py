# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import io
import json
import logging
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
    _run_collection_7zip_archive,
    _run_collection_mklink_junction,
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
        archive_path = Path(command[-2])
        list_path = Path(command[-1][1:])
        entries = list_path.read_text(encoding="utf-8").splitlines()
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
            for entry in entries:
                archive.write(self.cwd / Path(entry), arcname=entry)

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
    # Some Windows builds report the path through the temporary junction
    # instead of the relative path that was supplied in the list file.
    assert _collection_7zip_member_from_log_line(
        r"+ C:\Users\Test\AppData\Local\Temp\mvtb\mods\Mod A\readme.txt", sizes,
    ) == ("mods/mod a/readme.txt", 400)
    assert _collection_7zip_member_from_log_line(
        "\ufeff+  .\\mods\\Mod A\\readme.txt", sizes,
    ) == ("mods/mod a/readme.txt", 400)
    assert _collection_7zip_member_from_log_line(
        r"+ Compressing mods\Mod A\readme.txt", sizes,
    ) == ("mods/mod a/readme.txt", 400)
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


def test_7zip_is_used_when_vortex_staging_root_is_named_game_id(tmp_path):
    root = tmp_path
    staging = root / "skyrimse"
    mod_folder = staging / "Mod A"
    (mod_folder / "meshes").mkdir(parents=True)
    (mod_folder / "meshes" / "über.txt").write_bytes(b"vortex payload" * 50)

    manifest = _test_manifest()
    manifest["source"]["manager"] = "vortex"
    bundle = root / "vortex-collection.mvtb"
    create_bundle(bundle, manifest, logger=LOGGER)
    commands = []

    def fake_popen(command, **kwargs):
        commands.append((command, kwargs))
        return _FakeSevenZipProcess(command, **kwargs)

    with patch("mo2_vortex_bridge.vortex_files._find_seven_zip_executable", return_value="7z.exe"), \
         patch("mo2_vortex_bridge.vortex_direct._resolve_staging_folder", return_value=staging), \
         patch("mo2_vortex_bridge.collection_transfer._collection_mod_folder",
               return_value=(mod_folder, "Mod A")), \
         patch("mo2_vortex_bridge.collection_transfer.subprocess.Popen", side_effect=fake_popen):
        result = attach_collection_mod_files_archive(
            bundle, "vortex_profile", root, {}, "skyrimse", LOGGER,
        )

    assert result["archiveEngine"] == "7zip"
    assert len(commands) == 1
    archive_path = Path(result["modFilesArchive"])
    with zipfile.ZipFile(archive_path, "r") as archive:
        names = {item.filename for item in archive.infolist() if not item.is_dir()}
    assert "mods/Mod A/meshes/über.txt" in names
    # The archive always uses the portable `mods/` root, never the game ID.
    assert not any(name.startswith("skyrimse/") for name in names)
    assert not list(root.glob(".mvtb-collection-7zip-work-*"))


def test_windows_mklink_uses_raw_cmd_line_and_preserves_quoted_paths():
    from unittest.mock import Mock

    completed = Mock(returncode=0, stdout="")
    with patch("mo2_vortex_bridge.collection_transfer.subprocess.run", return_value=completed) as run, \
         patch("mo2_vortex_bridge.vortex_files._archive_subprocess_kwargs", return_value={}):
        result = _run_collection_mklink_junction(
            r"C:\Windows\System32\cmd.exe",
            r'mklink /J "C:\Temp Folder\mods" "D:\Game Mods"',
        )

    assert result is completed
    args, kwargs = run.call_args
    # CMD is deliberately given one raw command-line string, not an argv list
    # that would backslash-escape the embedded path quotes.
    assert isinstance(args[0], str)
    assert args[0] == (
        '"C:\\Windows\\System32\\cmd.exe" /d /s /c '
        '"mklink /J "C:\\Temp Folder\\mods" "D:\\Game Mods""'
    )
    assert "\\\"" not in args[0]
    assert kwargs["text"] is True
    assert kwargs["encoding"] == "utf-8"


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
    assert any(arg.startswith("-mmt=") for arg in command)
    assert "-bsp1" in command
    assert "-bb0" in command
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
