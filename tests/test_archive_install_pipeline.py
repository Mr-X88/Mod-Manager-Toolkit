from __future__ import annotations

import json
import logging
from pathlib import Path

from mo2_vortex_bridge import transfer


def test_finalize_mo2_archive_jobs_applies_metadata_only_to_verified_targets(
    tmp_path: Path, monkeypatch
) -> None:
    mods_dir = tmp_path / "mods"
    existing = mods_dir / "ExistingMod"
    installed = mods_dir / "NativeInstalledMod"
    existing.mkdir(parents=True)
    installed.mkdir(parents=True)
    for folder in (existing, installed):
        (folder / "meta.ini").write_text(
            "[Bridge Metadata]\nschemaVersion=1\nsourceManager=MO2\n",
            encoding="utf-8",
        )
    profile_dir = tmp_path / "profiles" / "Imported"
    profile_dir.mkdir(parents=True)
    # The program of a newly installed mod is registered afterwards.
    (tmp_path / "ModOrganizer.ini").write_text("[Settings]\n", encoding="utf-8")
    (profile_dir / "modlist.txt").write_text("+NativeInstalledMod\n+ExistingMod\n", encoding="utf-8")
    (installed / "meta.ini").write_text(
        "[General]\nmodid=52313\n[Bridge Metadata]\nschemaVersion=1\nsourceManager=MO2\n", encoding="utf-8")
    (installed / "EasyNPC.exe").write_bytes(b"MZ")
    bundle = tmp_path / "bundle.mvtb"
    bundle.write_bytes(b"not parsed by mocked apply_to_mo2")
    bundle_data = ({
        "mods": [
            {"id": "new-ref", "name": "New source"},
        ],
        "profiles": [{"gameDomain": "skyrimse"}],
        "game": {"domain": "skyrimse"},
    }, {})

    captured: dict[str, object] = {}

    def fake_apply_to_mo2(*args, **kwargs):
        captured["only_mod_refs"] = kwargs["only_mod_refs"]
        captured["target_map"] = kwargs["precomputed_target_by_mod_ref"]
        captured["skip_fomod_refs"] = kwargs["skip_fomod_refs"]
        return {
            "updated": 2,
            "matchedOrPlanned": 2,
            "items": [
                {"source": "Existing source", "target": str(existing), "status": "updated"},
                {"source": "New source", "target": str(installed), "status": "updated"},
            ],
        }

    monkeypatch.setattr(transfer, "apply_to_mo2", fake_apply_to_mo2)
    result = {
        "status": "created",
        "targetInstance": str(tmp_path),
        "targetModsDir": str(mods_dir),
        "targetProfile": str(profile_dir),
        "deferredMetadata": {
            "onlyModRefs": ["existing-ref"],
            "precomputedTargetByModRef": {"existing-ref": str(existing)},
            "skipFomodRefs": [],
        },
    }
    queue_result = {
        "finished": True,
        "bridgeWaitStatus": "completed",
        "jobs": [{
            "sourceModRef": "new-ref",
            "sourceModName": "New source",
            "status": "completed",
            "installedMod": "NativeInstalledMod",
        }],
    }

    finalized = transfer.finalize_mo2_archive_install_metadata(
        result, queue_result, bundle, logging.getLogger("test-archive-finalize"),
        bundle_data=bundle_data, matching_rows=[["name"]],
    )

    assert captured["only_mod_refs"] == {"existing-ref", "new-ref"}
    assert captured["target_map"] == {"existing-ref": existing.resolve(), "new-ref": installed.resolve()}
    assert captured["skip_fomod_refs"] == {"new-ref"}
    assert finalized["metadataFinalization"]["verifiedTargetRefs"] == 2
    assert finalized["metadataFinalization"]["metadataVerification"]["status"] == "verified"
    assert finalized["status"] != "created_with_warnings"
    assert [(item["exe"], item["action"]) for item in finalized["modTools"]] == [("EasyNPC.exe", "added")]
    report = json.loads((profile_dir / "transfer_report.json").read_text(encoding="utf-8"))
    assert report["metadataVerification"]["verified"] == 2


def test_finalize_mo2_archive_jobs_never_maps_failed_or_missing_installs(
    tmp_path: Path, monkeypatch
) -> None:
    mods_dir = tmp_path / "mods"
    mods_dir.mkdir()
    existing = mods_dir / "ExistingMod"
    existing.mkdir()
    (existing / "meta.ini").write_text(
        "[Bridge Metadata]\nschemaVersion=1\nsourceManager=MO2\n",
        encoding="utf-8",
    )
    profile_dir = tmp_path / "profiles" / "Imported"
    profile_dir.mkdir(parents=True)
    bundle = tmp_path / "bundle.mvtb"
    bundle.write_bytes(b"not parsed by mocked apply_to_mo2")
    bundle_data = ({
        "mods": [
            {"id": "failed-ref", "name": "Failed source"},
            {"id": "cancelled-ref", "name": "Cancelled source"},
        ],
        "profiles": [{"gameDomain": "skyrimse"}],
        "game": {"domain": "skyrimse"},
    }, {})
    captured: dict[str, object] = {}

    def fake_apply_to_mo2(*args, **kwargs):
        captured.update(kwargs)
        return {"updated": 1, "matchedOrPlanned": 1, "items": [
            {"source": "Existing source", "target": str(existing), "status": "updated"},
        ]}

    monkeypatch.setattr(transfer, "apply_to_mo2", fake_apply_to_mo2)
    result = {
        "status": "created",
        "targetModsDir": str(mods_dir),
        "targetProfile": str(profile_dir),
        "deferredMetadata": {
            "onlyModRefs": ["existing-ref"],
            "precomputedTargetByModRef": {"existing-ref": str(existing)},
            "skipFomodRefs": [],
        },
    }
    queue_result = {
        "finished": True,
        "bridgeWaitStatus": "completed",
        "jobs": [
            {"sourceModRef": "failed-ref", "status": "failed", "installedMod": "MissingFolder"},
            {"sourceModRef": "cancelled-ref", "status": "cancelled", "installedMod": None},
        ],
    }

    finalized = transfer.finalize_mo2_archive_install_metadata(
        result, queue_result, bundle, logging.getLogger("test-archive-finalize-failures"),
        bundle_data=bundle_data, matching_rows=[["name"]],
    )

    assert captured["only_mod_refs"] == {"existing-ref"}
    assert captured["precomputed_target_by_mod_ref"] == {"existing-ref": existing.resolve()}
    assert finalized["metadataFinalization"]["installedJobs"] == 0
    assert finalized["metadataFinalization"]["failedJobs"] == 1
    assert finalized["metadataFinalization"]["cancelledJobs"] == 1
    assert finalized["status"] == "created_with_warnings"


def test_finalize_mo2_archive_job_uses_the_folder_the_toolkit_created(tmp_path: Path, monkeypatch) -> None:
    mods_dir = tmp_path / "mods"
    installed = mods_dir / "NativeInstalledMod"
    installed.mkdir(parents=True)
    (installed / "meta.ini").write_text(
        "[General]\nversion=2.0\ninstallationFile=other-archive.7z\n"
        "[Bridge Metadata]\nschemaVersion=1\nsourceManager=MO2\n",
        encoding="utf-8",
    )
    profile_dir = tmp_path / "profiles" / "Imported"
    profile_dir.mkdir(parents=True)
    bundle = tmp_path / "bundle.mvtb"
    bundle.write_bytes(b"not parsed by mocked apply_to_mo2")
    bundle_data = ({
        "mods": [{"id": "new-ref", "name": "Source name", "archive": {"fileName": "source-archive.7z"}}],
        "profiles": [{"gameDomain": "skyrimse"}],
        "game": {"domain": "skyrimse"},
    }, {})
    captured: dict[str, object] = {}

    def fake_apply_to_mo2(*args, **kwargs):
        captured.update(kwargs)
        return {"updated": 0, "matchedOrPlanned": 0, "items": []}

    monkeypatch.setattr(transfer, "apply_to_mo2", fake_apply_to_mo2)
    result = {
        "status": "created",
        "targetModsDir": str(mods_dir),
        "targetProfile": str(profile_dir),
        "deferredMetadata": {
            "onlyModRefs": [],
            "precomputedTargetByModRef": {},
            "skipFomodRefs": [],
        },
    }
    queue_result = {
        "finished": True,
        "bridgeWaitStatus": "completed",
        "jobs": [{
            "sourceModRef": "new-ref",
            "sourceModName": "Source name",
            "status": "completed",
            "installedMod": "NativeInstalledMod",
        }],
    }

    finalized = transfer.finalize_mo2_archive_install_metadata(
        result, queue_result, bundle, logging.getLogger("test-archive-second-match-required"),
        bundle_data=bundle_data, matching_rows=[["archive_filename"]],
    )

    assert captured["only_mod_refs"] == {"new-ref"}
    assert captured["precomputed_target_by_mod_ref"] == {"new-ref": installed.resolve()}
    assert finalized["postInstallModMatching"]["newlyInstalledRefs"] == ["new-ref"]
    assert finalized["postInstallModMatching"]["newlyMatchedRefs"] == ["new-ref"]
    assert finalized["metadataFinalization"]["installedJobs"] == 1
