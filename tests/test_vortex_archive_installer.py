from __future__ import annotations

import json
from pathlib import Path

import pytest

from mo2_vortex_bridge import vortex_archive_installer as installer


def test_install_vortex_extension_copies_only_toolkit_owned_files(tmp_path: Path) -> None:
    user_data = tmp_path / "Vortex Data"
    user_data.mkdir()
    plugin_root = user_data / "plugins"
    other = plugin_root / "other-extension"
    other.mkdir(parents=True)
    (other / "keep.txt").write_text("keep", encoding="utf-8")

    installed = installer.install_vortex_archive_extension(user_data)

    assert installed == plugin_root / installer.EXTENSION_ID
    assert (installed / "info.json").is_file()
    assert (installed / "index.js").is_file()
    info = json.loads((installed / "info.json").read_text(encoding="utf-8"))
    assert info["id"] == installer.EXTENSION_ID
    assert (other / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_write_and_read_vortex_archive_queue(tmp_path: Path) -> None:
    user_data = tmp_path / "Vortex Data"
    user_data.mkdir()
    archive = tmp_path / "mod.7z"
    archive.write_bytes(b"archive")

    queue_path = installer.write_vortex_archive_queue(
        user_data,
        "skyrimse",
        [{"jobId": "job-1", "archivePath": str(archive), "sourceModRef": "source-1"}],
    )

    payload = installer.read_vortex_archive_queue(queue_path)
    assert payload["schema"] == 1
    assert payload["targetGameId"] == "skyrimse"
    assert payload["finished"] is False
    assert payload["jobs"][0]["status"] == "queued"
    assert Path(payload["jobs"][0]["archivePath"]) == archive.resolve()


def test_queue_rejects_missing_archive_and_invalid_game_id(tmp_path: Path) -> None:
    user_data = tmp_path / "Vortex Data"
    user_data.mkdir()

    with pytest.raises(ValueError):
        installer.write_vortex_archive_queue(user_data, "../skyrimse", [])

    with pytest.raises(FileNotFoundError):
        installer.write_vortex_archive_queue(
            user_data,
            "skyrimse",
            [{"archivePath": str(tmp_path / "missing.7z")}],
        )


def test_queue_refuses_to_overwrite_unfinished_jobs_while_vortex_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_data = tmp_path / "Vortex Data"
    user_data.mkdir()
    archive = tmp_path / "mod.7z"
    archive.write_bytes(b"archive")
    queue_path = installer.write_vortex_archive_queue(
        user_data, "skyrimse", [{"archivePath": str(archive)}]
    )

    def unknown() -> list[str]:
        raise OSError("process list unavailable")

    for state in (lambda: ["Vortex"], unknown):
        monkeypatch.setattr("mo2_vortex_bridge.vortex_direct.find_running_mod_managers", state)
        with pytest.raises(FileExistsError, match="Close Vortex"):
            installer.write_vortex_archive_queue(user_data, "skyrimse", [{"archivePath": str(archive)}])
    assert installer.read_vortex_archive_queue(queue_path)["finished"] is False


def test_queue_left_by_an_earlier_run_is_replaced_once_vortex_is_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_data = tmp_path / "Vortex Data"
    user_data.mkdir()
    archive = tmp_path / "mod.7z"
    archive.write_bytes(b"archive")
    jobs = [{"archivePath": str(archive), "modName": "First"}]
    queue_path = installer.write_vortex_archive_queue(user_data, "skyrimse", jobs)
    monkeypatch.setattr("mo2_vortex_bridge.vortex_direct.find_running_mod_managers", lambda: ["MO2"])

    installer.write_vortex_archive_queue(user_data, "skyrimse", [{**jobs[0], "modName": "Second"}])

    assert [job["modName"] for job in installer.read_vortex_archive_queue(queue_path)["jobs"]] == ["Second"]


def test_wait_accepts_only_finished_terminal_queue(tmp_path: Path) -> None:
    user_data = tmp_path / "Vortex Data"
    user_data.mkdir()
    archive = tmp_path / "mod.7z"
    archive.write_bytes(b"archive")
    queue_path = installer.write_vortex_archive_queue(
        user_data, "skyrimse", [{"archivePath": str(archive)}]
    )
    payload = installer.read_vortex_archive_queue(queue_path)
    payload["jobs"][0].update({"status": "completed", "installedModId": "installed-1"})
    payload["finished"] = True
    queue_path.write_text(json.dumps(payload), encoding="utf-8")

    result = installer.wait_for_vortex_archive_queue(queue_path, poll_interval=0.01)
    assert result["bridgeWaitStatus"] == "completed"


def test_wait_does_not_treat_unfinished_queue_as_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    user_data = tmp_path / "Vortex Data"
    user_data.mkdir()
    archive = tmp_path / "mod.7z"
    archive.write_bytes(b"archive")
    queue_path = installer.write_vortex_archive_queue(
        user_data, "skyrimse", [{"archivePath": str(archive)}]
    )
    monkeypatch.setattr(installer, "_vortex_is_running", lambda _logger=None: False)

    result = installer.wait_for_vortex_archive_queue(
        queue_path,
        poll_interval=0.01,
        startup_grace=0,
        closed_grace=0,
        extension_load_timeout=10,
    )
    assert result["finished"] is False
    assert result["bridgeWaitStatus"] == "vortex_closed_before_queue_finished"


def test_write_queue_preserves_target_profile_and_fomod_install_options(tmp_path: Path) -> None:
    user_data = tmp_path / "Vortex Data"
    user_data.mkdir()
    archive = tmp_path / "fomod-mod.zip"
    archive.write_bytes(b"archive")
    choices = {
        "type": "fomod",
        "options": [{
            "name": "Main",
            "groups": [{"name": "Variant", "choices": [{"name": "Option A", "idx": 1}]}],
        }],
    }

    queue_path = installer.write_vortex_archive_queue(
        user_data, "skyrimse", [{
            "archivePath": str(archive),
            "fomodArchiveInstallerMode": True,
            "fomodChoices": choices,
        }], target_profile_id="profile-target-123",
    )
    payload = installer.read_vortex_archive_queue(queue_path)
    assert payload["targetProfileId"] == "profile-target-123"
    assert payload["jobs"][0]["fomodArchiveInstallerMode"] is True
    assert payload["jobs"][0]["fomodChoices"] == choices


def test_mo2_saved_fomod_choices_are_converted_to_vortex_native_indices(tmp_path: Path) -> None:
    import zipfile

    archive = tmp_path / "sample-fomod.zip"
    module_config = b'''<?xml version="1.0" encoding="UTF-8"?>
    <config><moduleName>Example</moduleName><installSteps>
      <installStep name="Core"><optionalFileGroups>
        <group name="Body" type="SelectExactlyOne"><plugins>
          <plugin name="A - Default" type="Required" />
          <plugin name="B - Alternate" type="Optional" />
        </plugins></group>
        <group name="Textures" type="SelectAny"><plugins>
          <plugin name="HD" type="Optional" />
          <plugin name="2K" type="Optional" />
          <plugin name="4K" type="Optional" />
        </plugins></group>
      </optionalFileGroups></installStep>
    </installSteps></config>'''
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("wrapper/fomod/ModuleConfig.xml", module_config)

    choices, reason = installer.build_vortex_native_fomod_choices({
        "installerType": "fomod",
        "selectionState": "known",
        "selections": [
            {"stepName": "Core", "groupName": "Body", "groupType": "SelectExactlyOne",
             "selectedPlugins": ["B - Alternate"]},
            {"stepName": "Core", "groupName": "Textures", "groupType": "SelectAny",
             "selectedPlugins": ["HD", "4K"]},
        ],
    }, archive)

    assert reason is None
    assert choices == {
        "type": "fomod",
        "options": [{
            "name": "Core",
            "groups": [
                {"name": "Body", "choices": [{"name": "B - Alternate", "idx": 1}]},
                {"name": "Textures", "choices": [
                    {"name": "HD", "idx": 0}, {"name": "4K", "idx": 2},
                ]},
            ],
        }],
    }


def test_vortex_saved_fomod_choices_are_revalidated_against_selected_archive(tmp_path: Path) -> None:
    import zipfile

    archive = tmp_path / "vortex-source-fomod.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(
            "fomod/ModuleConfig.xml",
            '<config><installSteps><installStep name="Step"><optionalFileGroups>'
            '<group name="Group" type="SelectExactlyOne"><plugins>'
            '<plugin name="Other" type="Optional" /><plugin name="Option" type="Optional" />'
            '</plugins></group></optionalFileGroups></installStep></installSteps></config>',
        )
    raw_choices = {
        "type": "fomod",
        "options": [{"name": "Step", "groups": [{
            "name": "Group", "choices": [{"name": "Option", "idx": 1}],
        }]}],
    }
    result, reason = installer.build_vortex_native_fomod_choices({
        "selectionState": "known", "rawVortexChoices": raw_choices, "selections": [],
    }, archive)
    assert result == raw_choices
    assert reason is None

    # Same names, but a stale saved index is rederived from the selected archive.
    raw_choices["options"][0]["groups"][0]["choices"][0]["idx"] = 0
    result, reason = installer.build_vortex_native_fomod_choices({
        "selectionState": "known", "rawVortexChoices": raw_choices, "selections": [],
    }, archive)
    assert result == {
        "type": "fomod",
        "options": [{"name": "Step", "groups": [{
            "name": "Group", "choices": [{"name": "Option", "idx": 1}],
        }]}],
    }
    assert reason is None



def test_complete_fomod_selection_state_is_accepted_for_compatibility(tmp_path: Path) -> None:
    import zipfile

    archive = tmp_path / "complete-state.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(
            "fomod/ModuleConfig.xml",
            '<config><installSteps><installStep name="Step"><optionalFileGroups>'
            '<group name="Group" type="SelectAtMostOne"><plugins>'
            '<plugin name="Default" type="Optional" /></plugins></group>'
            '</optionalFileGroups></installStep></installSteps></config>',
        )
    choices, reason = installer.build_vortex_native_fomod_choices({
        "selectionState": "complete",
        "selections": [{"stepName": "Step", "groupName": "Group", "selectedPlugins": []}],
    }, archive)

    assert reason is None
    assert choices == {
        "type": "fomod",
        "options": [{"name": "Step", "groups": [{"name": "Group", "choices": []}]}],
    }

def test_unknown_or_partial_fomod_selections_fall_back_to_native_dialog(tmp_path: Path) -> None:
    archive = tmp_path / "mod.zip"
    archive.write_bytes(b"not a zip")
    result, reason = installer.build_vortex_native_fomod_choices({
        "installerType": "fomod", "selectionState": "partial", "selections": [],
    }, archive)
    assert result is None
    assert reason == "source_fomod_selection_not_complete"


def test_fomod_mapping_fails_closed_when_plugin_name_does_not_match_archive(tmp_path: Path) -> None:
    import zipfile

    archive = tmp_path / "sample.zip"
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr(
            "fomod/ModuleConfig.xml",
            '<config><installSteps><installStep name="Step"><optionalFileGroups>'
            '<group name="Group" type="SelectExactlyOne"><plugins>'
            '<plugin name="Option A" type="Optional" /></plugins></group>'
            '</optionalFileGroups></installStep></installSteps></config>',
        )
    result, reason = installer.build_vortex_native_fomod_choices({
        "selectionState": "known",
        "selections": [{"stepName": "Step", "groupName": "Group", "selectedPlugins": ["Wrong Option"]}],
    }, archive)
    assert result is None
    assert reason == "saved_fomod_plugin_cannot_be_resolved_uniquely"


def test_fomod_mapping_rejects_doctype_and_entity_declarations(tmp_path: Path) -> None:
    import zipfile

    archive = tmp_path / "unsafe.zip"
    xml = b'<!DOCTYPE config [<!ENTITY x SYSTEM "file:///etc/passwd">]><config>&x;</config>'
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("fomod/ModuleConfig.xml", xml)
    result, reason = installer.build_vortex_native_fomod_choices({
        "selectionState": "known",
        "selections": [{"stepName": "Step", "groupName": "Group", "selectedPlugins": []}],
    }, archive)
    assert result is None
    assert reason == "fomod_module_config_contains_forbidden_xml_declaration"


def test_vortex_extension_uses_download_install_event_and_saved_fomod_presets() -> None:
    extension = (
        Path(__file__).resolve().parents[1]
        / "src" / "mo2_vortex_bridge" / "data" / "vortex_plugin"
        / "mvtb-archive-installer" / "index.js"
    ).read_text(encoding="utf-8")
    assert 'api.events.emit("import-downloads"' in extension
    assert 'api.events.emit("start-install-download", downloadId, installOptions, finish)' in extension
    assert "choices: requestedChoices" in extension
    assert "unattended: requestedChoices !== undefined" in extension
    assert "profileId: typeof payload.targetProfileId" in extension
    assert 'api.events.emit("start-install", archivePath, finish)' not in extension


def test_vortex_extension_uses_native_installmanager_with_profile_and_fomod_preset(tmp_path: Path) -> None:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is not installed in this test environment")

    user_data = tmp_path / "Vortex Data"
    extension_dir = user_data / "plugins" / installer.EXTENSION_ID
    queue_dir = user_data / installer.QUEUE_FOLDER
    extension_dir.mkdir(parents=True)
    queue_dir.mkdir(parents=True)
    (extension_dir / "index.js").write_text(
        (Path(__file__).resolve().parents[1] / "src" / "mo2_vortex_bridge" / "data"
         / "vortex_plugin" / installer.EXTENSION_ID / "index.js").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    archive = tmp_path / "native-fomod.zip"
    archive.write_bytes(b"native archive bytes")
    payload = {
        "schema": 1,
        "targetGameId": "skyrimse",
        "targetProfileId": "profile-target-129",
        "finished": False,
        "jobs": [{
            "jobId": "fomod-job-1",
            "archivePath": str(archive),
            "status": "queued",
            "modName": "Test FOMOD Mod",
            "fomodArchiveInstallerMode": True,
            "fomodChoices": {
                "type": "fomod",
                "options": [{"name": "Step", "groups": [{
                    "name": "Group", "choices": [{"name": "Preset Option", "idx": 1}],
                }]}],
            },
        }],
    }
    queue_path = queue_dir / "queue.json"
    queue_path.write_text(json.dumps(payload), encoding="utf-8")

    script = r"""
const fs = require('fs');
const path = require('path');
const crypto = require('crypto');
const init = require(process.argv[1]);
const queuePath = process.argv[2];
const sourceArchive = process.argv[3];
const userData = process.argv[4];
const listeners = {};
const state = {
  settings: { gameMode: { current: 'skyrimse' } },
  persistent: { downloads: { files: {} }, mods: { skyrimse: {} } },
};
let sequence = [];
const api = {
  getState: () => state,
  events: {
    on: (name, callback) => { (listeners[name] ||= []).push(callback); },
    emit: (name, ...args) => {
      sequence.push(name);
      if (name === 'import-downloads') {
        const [paths, callback] = args;
        if (paths.length !== 1 || !fs.existsSync(paths[0])) throw new Error('archive copy was not staged');
        const destination = path.join(userData, 'Downloads', path.basename(paths[0]));
        fs.mkdirSync(path.dirname(destination), { recursive: true });
        fs.renameSync(paths[0], destination);
        const id = 'download-local-1';
        const md5 = crypto.createHash('md5').update(fs.readFileSync(destination)).digest('hex');
        state.persistent.downloads.files[id] = {
          id, localPath: path.basename(destination), state: 'finished',
          game: ['skyrimse'], fileMD5: md5,
        };
        callback([id]);
        return;
      }
      if (name === 'start-install-download') {
        const [downloadId, options, callback] = args;
        if (downloadId !== 'download-local-1') throw new Error('wrong download id');
        if (options.profileId !== 'profile-target-129') throw new Error('wrong target profile id');
        if (options.unattended !== true) throw new Error('saved FOMOD preset was not run unattended');
        if (options.choices?.type !== 'fomod' || options.choices.options[0].groups[0].choices[0].idx !== 1) {
          throw new Error('native FOMOD choices were not passed');
        }
        state.persistent.mods.skyrimse['installed-mod-1'] = {
          attributes: { modName: 'Test FOMOD Mod' },
        };
        callback(null, 'installed-mod-1');
        return;
      }
      (listeners[name] || []).forEach((callback) => callback(...args));
    },
  },
  showErrorNotification: (_title, error) => { throw error; },
};
init({ api });
setTimeout(() => {
  try {
    const result = JSON.parse(fs.readFileSync(queuePath, 'utf8'));
    const job = result.jobs[0];
    if (!result.finished || job.status !== 'completed' || job.fomodPresetUsed !== true) {
      throw new Error('archive queue did not finish with native FOMOD preset');
    }
    if (job.installedModId !== 'installed-mod-1' || job.downloadId !== 'download-local-1') {
      throw new Error('installed/download identity was not read back');
    }
    if (sequence.indexOf('import-downloads') < 0 || sequence.indexOf('start-install-download') < sequence.indexOf('import-downloads')) {
      throw new Error('Vortex downloads import did not precede native install');
    }
    if (!fs.existsSync(sourceArchive)) throw new Error('Toolkit source archive was moved or deleted');
    process.exit(0);
  } catch (error) {
    console.error(error.stack || error);
    process.exit(1);
  }
}, 3300);
"""
    completed = subprocess.run(
        [node, "-e", script, str(extension_dir / "index.js"), str(queue_path), str(archive), str(user_data)],
        capture_output=True, text=True, timeout=12, check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_write_vortex_archive_queue_accepts_exact_nexus_download_job(tmp_path: Path) -> None:
    user_data = tmp_path / "Vortex Data"
    user_data.mkdir()
    downloads = tmp_path / "Vortex Downloads"
    downloads.mkdir()
    queue_path = installer.write_vortex_archive_queue(
        user_data, "skyrimse", [{
            "jobId": "nexus-job", "archivePath": None,
            "nexusModId": "123", "nexusFileId": "456",
            "downloadSource": "nexus", "downloadRequired": True,
        }],
        target_profile_id="profile-1", target_download_directory=downloads,
    )
    payload = installer.read_vortex_archive_queue(queue_path)
    assert payload["targetDownloadDirectory"] == str(downloads.resolve())
    assert payload["phase"] == "downloading"
    assert payload["downloadsPrepared"] is False
    assert payload["jobs"][0]["archivePath"] is None
    assert payload["jobs"][0]["downloadRequired"] is True
    assert payload["jobs"][0]["nexusModId"] == 123
    assert payload["jobs"][0]["nexusFileId"] == 456


def test_write_vortex_archive_queue_rejects_incomplete_nexus_download_identity(tmp_path: Path) -> None:
    user_data = tmp_path / "Vortex Data"
    user_data.mkdir()
    import pytest
    with pytest.raises(ValueError, match="valid Nexus mod/file ID pair"):
        installer.write_vortex_archive_queue(
            user_data, "skyrimse", [{"archivePath": None, "nexusModId": 123}],
        )


def test_vortex_extension_uses_native_nexus_download_and_exact_identity_validation() -> None:
    extension = (
        Path(__file__).resolve().parents[1]
        / "src" / "mo2_vortex_bridge" / "data" / "vortex_plugin"
        / "mvtb-archive-installer" / "index.js"
    ).read_text(encoding="utf-8")
    assert 'api.emitAndAwait("nexus-download", gameId, modId, fileId)' in extension
    assert 'identity.modId === modId && identity.fileId === fileId' in extension
    assert "Downloaded archive size does not match the source metadata" in extension
    assert "Downloaded archive MD5 does not match the source metadata" in extension
    assert "downloadRequired: false" in extension
    assert "payload.downloadsPrepared !== true" in extension
    assert "payload.downloadsPrepared = true" in extension
    assert extension.index("payload.downloadsPrepared !== true") < extension.index('api.events.emit("start-install-download"')
    assert 'path.basename(String(download.localPath || "")).toLowerCase()' in extension
