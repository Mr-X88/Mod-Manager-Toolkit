from __future__ import annotations

import logging
from pathlib import Path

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


def test_ambiguous_matching_archives_are_rejected(tmp_path: Path):
    downloads = tmp_path / "downloads"
    (downloads / "one").mkdir(parents=True)
    (downloads / "two").mkdir(parents=True)
    _archive(downloads / "one", "ExampleMod-123-1-0.zip")
    _archive(downloads / "two", "ExampleMod-123-1-0.zip")

    assert find_mo2_download_archive(downloads, _record()) is None


def test_preflight_returns_found_archives_by_source_reference(tmp_path: Path):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    archive = _archive(downloads, "ExampleMod-123-1-0.zip")

    found = find_archives_for_records(downloads, [_record()])

    assert found == {"source-mod-ref": archive.resolve()}


def test_missing_or_unreadable_download_folder_is_non_fatal(tmp_path: Path):
    assert find_mo2_download_archive(tmp_path / "missing", _record()) is None
    assert find_archives_for_records(tmp_path / "missing", [_record()]) == {}


def test_global_mo2_queue_launch_selects_the_correct_instance_and_profile(tmp_path: Path, monkeypatch):
    import subprocess
    import mo2_vortex_bridge.mo2_archive_installer as archive_installer

    instance = tmp_path / "AppData" / "ModOrganizer" / "SkyrimSE"
    instance.mkdir(parents=True)
    exe_dir = tmp_path / "Program Files" / "Mod Organizer 2"
    exe_dir.mkdir(parents=True)
    executable = exe_dir / "ModOrganizer.exe"
    executable.write_bytes(b"stub")
    ini = instance / "ModOrganizer.ini"
    ini.write_text("[General]\n", encoding="utf-8")
    monkeypatch.setattr(archive_installer, "_mo2_paths", lambda _root: {
        "executable": str(executable), "ini": ini,
    })
    calls = []
    class _Process:
        pid = 1234
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kwargs: calls.append((args, kwargs)) or _Process())

    process = archive_installer.launch_mo2_archive_queue(instance, "Bridge Target", logging.getLogger("test"))

    assert process.pid == 1234
    assert calls[0][0] == [str(executable), "--instance", "SkyrimSE", "--profile", "Bridge Target"]
    assert calls[0][1]["cwd"] == str(exe_dir)


def test_portable_mo2_queue_launch_keeps_the_portable_instance_context(tmp_path: Path, monkeypatch):
    import subprocess
    import mo2_vortex_bridge.mo2_archive_installer as archive_installer

    instance = tmp_path / "Portable MO2"
    instance.mkdir()
    executable = instance / "ModOrganizer.exe"
    executable.write_bytes(b"stub")
    ini = instance / "ModOrganizer.ini"
    ini.write_text("[General]\n", encoding="utf-8")
    monkeypatch.setattr(archive_installer, "_mo2_paths", lambda _root: {
        "executable": str(executable), "ini": ini,
    })
    calls = []
    class _Process:
        pid = 5678
    monkeypatch.setattr(subprocess, "Popen", lambda args, **kwargs: calls.append((args, kwargs)) or _Process())

    process = archive_installer.launch_mo2_archive_queue(instance, "Bridge Target", logging.getLogger("test"))

    assert process.pid == 5678
    assert calls[0][0] == [str(executable), "--profile", "Bridge Target"]


def test_queue_namespace_isolated_by_instance_and_profile(tmp_path: Path):
    from mo2_vortex_bridge.mo2_archive_installer import mo2_profile_queue_namespace

    profiles_a = tmp_path / "instance-a" / "profiles"
    profiles_b = tmp_path / "instance-b" / "profiles"
    assert mo2_profile_queue_namespace(profiles_a, "Default") != mo2_profile_queue_namespace(profiles_b, "Default")
    assert mo2_profile_queue_namespace(profiles_a, "Default") != mo2_profile_queue_namespace(profiles_a, "Bridge Target")
    assert mo2_profile_queue_namespace(profiles_a, "Default") == mo2_profile_queue_namespace(profiles_a, "Default")


def test_archive_queue_is_written_to_instance_profile_namespace(tmp_path: Path, monkeypatch):
    import json
    import mo2_vortex_bridge.mo2_archive_installer as archive_installer

    instance = tmp_path / "MO2Instance"
    profiles = instance / "profiles"
    profile = profiles / "Bridge Target"
    profile.mkdir(parents=True)
    executable = instance / "ModOrganizer.exe"
    executable.write_bytes(b"stub")
    archive = tmp_path / "ExampleMod.zip"
    archive.write_bytes(b"archive")
    monkeypatch.setattr(archive_installer, "_mo2_paths", lambda _root: {
        "executable": executable, "profiles": profiles,
    })

    queue_file = archive_installer.write_mo2_archive_queue(
        instance, "Bridge Target", [{"archivePath": str(archive), "modName": "Example Mod"}],
    )

    namespace = archive_installer.mo2_profile_queue_namespace(profiles, "Bridge Target")
    assert queue_file.parent.name == namespace
    payload = json.loads(queue_file.read_text(encoding="utf-8"))
    assert payload["targetProfile"] == "Bridge Target"
    assert Path(payload["targetProfilePath"]) == profile
    assert payload["queueNamespace"] == namespace
    assert payload["jobs"][0]["status"] == "queued"
    assert payload["phase"] == "downloading"
    assert payload["downloadsPrepared"] is False


def test_failed_mo2_archive_queue_is_terminal_and_can_be_replaced(tmp_path: Path, monkeypatch):
    import json
    import mo2_vortex_bridge.mo2_archive_installer as archive_installer

    instance = tmp_path / "MO2Instance"
    profiles = instance / "profiles"
    (profiles / "Bridge Target").mkdir(parents=True)
    executable = instance / "ModOrganizer.exe"
    executable.write_bytes(b"stub")
    archive = tmp_path / "First.zip"
    archive.write_bytes(b"first")
    second_archive = tmp_path / "Second.zip"
    second_archive.write_bytes(b"second")
    monkeypatch.setattr(archive_installer, "_mo2_paths", lambda _root: {
        "executable": executable, "profiles": profiles,
    })
    queue_file = archive_installer.write_mo2_archive_queue(
        instance, "Bridge Target", [{"archivePath": str(archive)}],
    )
    payload = json.loads(queue_file.read_text(encoding="utf-8"))
    payload["jobs"][0]["status"] = "failed"
    payload["finished"] = True
    queue_file.write_text(json.dumps(payload), encoding="utf-8")
    replaced = archive_installer.write_mo2_archive_queue(
        instance, "Bridge Target", [{"archivePath": str(second_archive)}],
    )
    updated = json.loads(replaced.read_text(encoding="utf-8"))
    assert updated["jobs"][0]["archivePath"] == str(second_archive.resolve())


def test_mo2_archive_queue_accepts_exact_nexus_download_job(tmp_path: Path, monkeypatch):
    import json
    import mo2_vortex_bridge.mo2_archive_installer as archive_installer

    instance = tmp_path / "MO2Instance"
    profiles = instance / "profiles"
    profile = profiles / "Bridge Target"
    profile.mkdir(parents=True)
    executable = instance / "ModOrganizer.exe"
    executable.write_bytes(b"stub")
    monkeypatch.setattr(archive_installer, "_mo2_paths", lambda _root: {
        "executable": executable, "profiles": profiles,
    })

    queue_file = archive_installer.write_mo2_archive_queue(
        instance, "Bridge Target", [{
            "modName": "Downloaded Mod", "nexusModId": "123", "nexusFileId": "456",
            "downloadSource": "nexus", "downloadRequired": True,
            "expectedArchiveFileName": "Downloaded-Mod-123-1-0.zip",
        }],
    )
    job = json.loads(queue_file.read_text(encoding="utf-8"))["jobs"][0]
    assert job["archivePath"] is None
    assert job["nexusModId"] == 123
    assert job["nexusFileId"] == 456
    assert job["downloadSource"] == "nexus"
    assert job["status"] == "queued"
    payload = json.loads(queue_file.read_text(encoding="utf-8"))
    assert payload["phase"] == "downloading"
    assert payload["downloadsPrepared"] is False


def test_mo2_archive_queue_rejects_nexus_job_without_both_ids(tmp_path: Path, monkeypatch):
    import pytest
    import mo2_vortex_bridge.mo2_archive_installer as archive_installer

    instance = tmp_path / "MO2Instance"
    profiles = instance / "profiles"
    (profiles / "Bridge Target").mkdir(parents=True)
    executable = instance / "ModOrganizer.exe"
    executable.write_bytes(b"stub")
    monkeypatch.setattr(archive_installer, "_mo2_paths", lambda _root: {
        "executable": executable, "profiles": profiles,
    })

    with pytest.raises(ValueError, match="valid Nexus mod/file ID pair"):
        archive_installer.write_mo2_archive_queue(
            instance, "Bridge Target", [{"nexusModId": 123, "archivePath": None}],
        )


def test_mo2_queue_runner_uses_native_authenticated_download_manager():
    from pathlib import Path
    plugin = (Path(__file__).resolve().parents[1] / "src" / "mo2_vortex_bridge"
              / "data" / "mo2_plugin" / "MVTBArchiveInstaller" / "plugin.py").read_text(encoding="utf-8")
    assert "organizer.downloadManager()" in plugin
    assert "onDownloadComplete(self._on_download_complete)" in plugin
    assert "onDownloadFailed(self._on_download_failed)" in plugin
    assert "startDownloadNexusFile(nexus_mod_id, nexus_file_id)" in plugin
    assert "Downloaded archive failed identity verification" in plugin
    assert "self._active_download_ids" in plugin
    assert "MO2 was restarted while the native Nexus download was active" in plugin
    assert 'payload.get("downloadsPrepared") is not True' in plugin
    assert plugin.index('payload.get("downloadsPrepared") is not True') < plugin.index("self._organizer.installMod(")
    assert 'payload["downloadsPrepared"] = True' in plugin
