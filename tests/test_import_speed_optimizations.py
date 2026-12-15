# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge.companion import _manifest_base
from mo2_vortex_bridge.bundle import create_bundle
from mo2_vortex_bridge.transfer import (
    _copy_missing_mod_folder_to_mo2,
    plan_collection_mo2_mod_file_refs,
    rollback_created_mo2_mod_folders,
)
from mo2_vortex_bridge.vortex_direct import plan_collection_vortex_mod_file_refs

LOGGER = logging.getLogger("test.import-speed-optimizations")
LOGGER.addHandler(logging.NullHandler())


def _collection_bundle(path: Path) -> Path:
    manifest = _manifest_base(
        "skyrimspecialedition", "Skyrim Special Edition", "vortex", "Speed test", "Preflight test",
    )
    manifest["mods"] = [{
        "id": "mod-a", "name": "Mod A", "version": "1.0",
        "archive": {"fileName": "mod-a.zip"},
        "identifiers": {"nexusModId": 123, "nexusFileId": 1, "other": {}},
        "source": {"type": "nexus", "gameId": "skyrimspecialedition"},
    }]
    manifest["profiles"] = [{
        "id": "profile-a", "name": "Speed test", "manager": "vortex",
        "gameDomain": "skyrimspecialedition",
        "mods": [{"modRef": "mod-a", "enabled": True}], "pluginOrder": [],
    }]
    create_bundle(path, manifest, logger=LOGGER)
    return path


def test_collection_mo2_preflight_marks_only_unmatched_mods_as_needing_payload(tmp_path):
    instance = tmp_path / "MO2"
    (instance / "mods").mkdir(parents=True)
    (instance / "profiles" / "Default").mkdir(parents=True)
    (instance / "ModOrganizer.ini").write_text(
        "[General]\ngameName=Skyrim Special Edition\n", encoding="utf-8",
    )
    bundle = _collection_bundle(tmp_path / "collection.mvtb")

    assert plan_collection_mo2_mod_file_refs(bundle, instance, LOGGER) == {"mod-a"}

    existing = instance / "mods" / "Mod A"
    existing.mkdir()
    (existing / "meta.ini").write_text(
        "[General]\nname=Mod A\nversion=1.0\n", encoding="utf-8",
    )
    assert plan_collection_mo2_mod_file_refs(bundle, instance, LOGGER) == set()


def test_collection_mo2_preflight_treats_missing_mods_directory_as_empty_target(tmp_path):
    instance = tmp_path / "MO2"
    (instance / "profiles" / "Default").mkdir(parents=True)
    (instance / "ModOrganizer.ini").write_text(
        "[General]\ngameName=Skyrim Special Edition\n", encoding="utf-8",
    )
    bundle = _collection_bundle(tmp_path / "collection.mvtb")

    assert not (instance / "mods").exists()
    assert plan_collection_mo2_mod_file_refs(bundle, instance, LOGGER) == {"mod-a"}
    # The read-only matching preflight must not create the missing Mods folder.
    assert not (instance / "mods").exists()

def test_collection_mo2_preflight_respects_disabled_profile_membership(tmp_path):
    instance = tmp_path / "MO2"
    (instance / "mods").mkdir(parents=True)
    (instance / "profiles" / "Default").mkdir(parents=True)
    (instance / "ModOrganizer.ini").write_text(
        "[General]\ngameName=Skyrim Special Edition\n", encoding="utf-8",
    )
    bundle = _collection_bundle(tmp_path / "collection.mvtb")
    assert plan_collection_mo2_mod_file_refs(
        bundle, instance, LOGGER, selection={"profile_membership": False},
    ) == set()


def test_collection_vortex_preflight_skips_leveldb_when_profile_membership_is_disabled():
    manifest = {
        "source": {"manager": "vortex"},
        "game": {"domain": "skyrimspecialedition"},
        "mods": [{"id": "mod-a", "name": "Mod A"}],
        "profiles": [{"id": "profile-a", "mods": [{"modRef": "mod-a", "enabled": True}]}],
    }
    assert plan_collection_vortex_mod_file_refs(
        manifest, [{"modRef": "mod-a", "enabled": True}],
        "not-a-real-user-data-path", "skyrimspecialedition", LOGGER,
        platform_name="nt", selection={"profile_membership": False},
    ) == set()


def test_collection_vortex_preflight_reuses_a_uniquely_matched_installed_mod(tmp_path):
    user_data = tmp_path / "Vortex Data"
    user_data.mkdir()
    staging = user_data / "skyrimse" / "mods"
    installed = staging / "mod-a"
    installed.mkdir(parents=True)
    state = {
        "persistent": {
            "mods": {"skyrimse": {
                "vortex-mod-key": {
                    "id": "vortex-mod-key", "state": "installed",
                    "installationPath": "mod-a",
                    "attributes": {"modName": "Mod A", "version": "1.0"},
                },
            }},
            "profiles": {},
            "downloads": {"files": {}},
        },
        "settings": {"mods": {"installPath": {"skyrimse": str(staging)}}},
    }
    manifest = {
        "source": {"manager": "vortex"},
        "game": {"domain": "skyrimspecialedition"},
        "mods": [{"id": "mod-a", "name": "Mod A", "version": "1.0",
                  "archive": {"fileName": "mod-a.zip"}}],
    }
    with patch("mo2_vortex_bridge.vortex_direct.ensure_mod_managers_closed"),          patch("mo2_vortex_bridge.vortex_direct.clear_stale_vortex_leveldb_lock"),          patch("mo2_vortex_bridge.vortex_direct.load_vortex_leveldb_state", return_value=state):
        needed = plan_collection_vortex_mod_file_refs(
            manifest, [{"modRef": "mod-a", "enabled": True}],
            user_data, "skyrimse", LOGGER, platform_name="nt",
        )
    assert needed == set()


def test_mo2_same_volume_collection_import_moves_payload_and_strips_source_metadata(tmp_path):
    source = tmp_path / "extracted" / "Mod A"
    target = tmp_path / "MO2" / "mods" / "Mod A"
    (source / "meshes").mkdir(parents=True)
    (source / "meshes" / "body.nif").write_bytes(b"mod payload")
    (source / "meta.ini").write_text("[General]\nname=foreign\n", encoding="utf-8")
    (source / "Example.mohidden").write_text("hidden", encoding="utf-8")

    stats = _copy_missing_mod_folder_to_mo2(
        source, target, LOGGER, allow_source_move=True,
    )

    assert stats["filesMoved"] == 1
    assert stats["bytesMoved"] == len(b"mod payload")
    assert not source.exists()
    assert (target / "meshes" / "body.nif").read_bytes() == b"mod payload"
    assert not (target / "meta.ini").exists()
    assert not (target / "Example.mohidden").exists()


def test_profile_transfer_copy_fallback_does_not_move_live_source(tmp_path):
    source = tmp_path / "source" / "Mod A"
    target = tmp_path / "MO2" / "mods" / "Mod A"
    source.mkdir(parents=True)
    (source / "body.nif").write_bytes(b"live source")

    _copy_missing_mod_folder_to_mo2(source, target, LOGGER, allow_source_move=False)

    assert source.is_dir()
    assert (source / "body.nif").read_bytes() == b"live source"
    assert (target / "body.nif").read_bytes() == b"live source"


def test_mo2_transaction_rollback_removes_only_journaled_direct_child_folders(tmp_path):
    instance = tmp_path / "MO2"
    mods = instance / "mods"
    new_mod = mods / "Newly imported Mod"
    existing_mod = mods / "Existing Mod"
    outside = tmp_path / "outside"
    new_mod.mkdir(parents=True)
    existing_mod.mkdir()
    outside.mkdir()
    (new_mod / "body.nif").write_bytes(b"new")
    (existing_mod / "body.nif").write_bytes(b"keep")

    with patch("mo2_vortex_bridge.transfer.resolve_mo2_instance", return_value=instance), \
         patch("mo2_vortex_bridge.transfer.mo2_instance_paths", return_value={"mods": mods}):
        result = rollback_created_mo2_mod_folders([str(new_mod), str(outside)], instance, LOGGER)

    assert result == {"removed": 1, "preserved": 1}
    assert not new_mod.exists()
    assert (existing_mod / "body.nif").read_bytes() == b"keep"
    assert outside.is_dir()
