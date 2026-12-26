from __future__ import annotations

import hashlib
from copy import deepcopy
import json
import pytest
from pathlib import Path

from mo2_vortex_bridge import FORMAT_ID, SCHEMA_VERSION
from mo2_vortex_bridge.bundle import BundleError, _json_bytes, read_bundle_contents
from mo2_vortex_bridge.interchange_schema import (
    build_interchange_schema_v2,
    ensure_interchange_schema_v2,
    project_interchange_schema_v2,
    validate_interchange_schema_v2,
)


def _fomod(selected: str) -> dict:
    deselected = "4K" if selected == "2K" else "2K"
    return {
        "installerType": "fomod",
        "selectionState": "known",
        "selectionSource": "saved_test_data",
        "moduleConfigSha256": "b" * 64,
        "moduleConfigIdentityState": "verified",
        "selections": [{
            "stepName": "Main", "groupName": "Textures",
            "groupType": "SelectExactlyOne",
            "selectedPlugins": [selected], "deselectedPlugins": [deselected],
        }],
    }


def _manifest() -> dict:
    mod = {
        "id": "nexus-mod-12-file-34",
        "name": "Example Mod",
        "version": "1.2",
        "identifiers": {"nexusModId": 12, "nexusFileId": 34, "other": {}},
        "archive": {
            "fileName": "Example-12-34-1-2.7z", "format": "7z",
            "sizeBytes": 123456, "sha256": "a" * 64,
        },
        "pluginFiles": ["Example.esp"],
        "dependencies": [],
        "fomod": None,
        "extensions": {"vortex": {"modRules": [{
            "type": "after", "reference": {"id": "external-mod", "idHint": "External Mod"},
        }]}},
    }
    profiles = [
        {
            "id": "profile-a", "name": "Profile A", "manager": "mo2",
            "mods": [{"modRef": mod["id"], "enabled": True, "priority": 10,
                      "fomod": _fomod("2K")}],
            "pluginOrder": ["Skyrim.esm", "Example.esp"],
            "settings": {"pluginsTxt": "*Skyrim.esm\n*Example.esp\n", "loadOrderRules": [{"type": "after", "from": "A", "to": "B"}]},
        },
        {
            "id": "profile-b", "name": "Profile B", "manager": "vortex",
            "mods": [{"modRef": mod["id"], "enabled": True, "priority": 20,
                      "fomod": _fomod("4K")}],
            "pluginOrder": ["Skyrim.esm", "Example.esp"],
            "settings": {"pluginsTxt": "*Skyrim.esm\n*Example.esp\n"},
        },
    ]
    return {
        "format": FORMAT_ID, "schemaVersion": SCHEMA_VERSION,
        "package": {"id": "pkg-1", "name": "Package", "createdAt": "2026-12-18T00:00:00Z"},
        "game": {"domain": "skyrimse"}, "source": {"manager": "mo2"},
        "mods": [mod], "profiles": profiles,
    }


def test_schema_v2_keeps_archive_identity_and_profile_scoped_fomod_variants_separate():
    manifest = build_interchange_schema_v2(_manifest())

    graph = manifest["interchangeSchema"]
    assert len(graph["mods"]) == 1  # one concrete downloadable Nexus file/version
    assert len(graph["archives"]) == 1
    archive = graph["archives"][0]
    assert "mods" not in manifest and "profiles" not in manifest
    assert archive["fileName"] == "Example-12-34-1-2.7z"
    assert archive["sizeBytes"] == 123456
    assert archive["sha256"] == "a" * 64
    assert len(graph["installations"]) == 2
    assert len(graph["installVariants"]) == 2
    assert {item["archiveRef"] for item in graph["installVariants"]} == {archive["id"]}
    assert {item["identityState"] for item in graph["installVariants"]} == {"bound"}
    assert {item["archiveIdentityStrength"] for item in graph["installVariants"]} == {"content_hash"}
    assert all(len(item["moduleConfigSha256"]) == 64 for item in graph["installVariants"])
    assert {item["moduleConfigIdentityState"] for item in graph["installVariants"]} == {"verified"}
    assert all(len(item["optionsSignature"]) == 64 for item in graph["installVariants"])
    assert all(len(item["optionSignatures"][0]["signature"]) == 64 for item in graph["installVariants"])
    assert {item["fomod"]["selections"][0]["selectedPlugins"][0]
            for item in graph["installations"]} == {"2K", "4K"}
    assert graph["installations"][0]["modOrder"] == 10
    assert graph["plugins"]
    assert graph["plugins"][0]["profileRef"] in {"profile-a", "profile-b"}
    assert len(graph["relationships"]) == 1
    assert graph["relationships"][0]["sourceModRef"] == "nexus-mod-12-file-34"
    assert any(item["type"] == "loadOrderRules" for item in graph["profileRules"])
    assert validate_interchange_schema_v2(manifest) == []


def test_schema_v2_projection_is_idempotent_and_does_not_mutate_source():
    original = _manifest()
    before = json.loads(json.dumps(original))
    first = build_interchange_schema_v2(original)
    second = build_interchange_schema_v2(first)
    assert original == before
    assert first == second
    assert "mods" not in first and "profiles" not in first


def test_schema_one_bundle_is_rejected_after_integrity_verification(tmp_path: Path):
    legacy = _manifest()
    legacy["schemaVersion"] = "1.0.0"
    legacy_bytes = _json_bytes(legacy)
    envelope = {
        "containerFormat": "mvtb-json", "containerVersion": 1,
        "manifest": legacy, "files": {},
        "integrity": {"algorithm": "sha256", "files": {
            "manifest.json": hashlib.sha256(legacy_bytes).hexdigest(),
        }},
    }
    path = tmp_path / "legacy.mvtb.json"
    path.write_bytes(_json_bytes(envelope))

    with pytest.raises(ValueError, match="Schema 1 packages are not supported"):
        read_bundle_contents(path)



def test_schema_v2_bundle_persists_one_canonical_graph_and_projects_for_manager(tmp_path: Path):
    from mo2_vortex_bridge.bundle import create_bundle

    path = tmp_path / "canonical.mvtb"
    create_bundle(path, _manifest())
    with __import__("zipfile").ZipFile(path, "r") as archive:
        persisted = json.loads(archive.read("manifest.json").decode("utf-8"))

    assert "mods" not in persisted and "profiles" not in persisted
    graph = persisted["interchangeSchema"]
    assert graph["mods"] and graph["profiles"]
    assert graph["archives"] and graph["installations"]
    assert not any(key in persisted for key in (
        "archives", "installVariants", "installations", "relationships", "plugins",
        "profileRules", "collections", "sourceMetadata",
    ))

    manager_view, _members = read_bundle_contents(path)
    assert manager_view["mods"][0]["id"] == graph["mods"][0]["id"]
    assert manager_view["profiles"][0]["id"] == graph["profiles"][0]["id"]
    # The canonical graph is also available and is not aliased to the projection.
    manager_view["mods"][0]["name"] = "Changed in adapter"
    assert manager_view["interchangeSchema"]["mods"][0]["name"] != "Changed in adapter"


def test_transitional_flat_schema2_package_is_normalized_not_treated_as_schema1(tmp_path: Path):
    # Transitional v0.152 packages already declared Schema 2 but kept the
    # manager records at the root. They are normalized at the import boundary;
    # Schema 1 remains unsupported.
    from mo2_vortex_bridge.bundle import _json_bytes

    transitional = _manifest()
    transitional["interchangeSchema"] = {
        "version": 2, "model": "mmt-portable-mod-interchange",
        "compatibilityProjection": "mods+profiles",
    }
    data = _json_bytes(transitional)
    envelope = {
        "containerFormat": "mvtb-json", "containerVersion": 1,
        "manifest": transitional, "files": {},
        "integrity": {"algorithm": "sha256", "files": {
            "manifest.json": hashlib.sha256(data).hexdigest(),
        }},
    }
    path = tmp_path / "transitional-schema2.json"
    path.write_bytes(_json_bytes(envelope))

    manager_view, _members = read_bundle_contents(path)
    assert manager_view["mods"][0]["id"] == "nexus-mod-12-file-34"
    assert manager_view["interchangeSchema"]["mods"][0]["id"] == "nexus-mod-12-file-34"
    assert "compatibilityProjection" not in manager_view["interchangeSchema"]


def test_create_bundle_rejects_schema1_instead_of_upgrading_it(tmp_path: Path):
    from mo2_vortex_bridge.bundle import BundleError, create_bundle

    legacy = _manifest()
    legacy["schemaVersion"] = "1.0.0"
    with pytest.raises(BundleError, match="Schema 1 packages are not supported"):
        create_bundle(tmp_path / "schema1.mvtb", legacy)


def test_equal_content_hash_does_not_merge_different_archive_name_size_pairs():
    manifest = _manifest()
    second = json.loads(json.dumps(manifest["mods"][0]))
    second["id"] = "nexus-mod-12-file-35"
    second["identifiers"]["nexusFileId"] = 35
    second["archive"]["fileName"] = "Example-12-35-1-2.7z"
    second["archive"]["sizeBytes"] = 123457
    manifest["mods"].append(second)
    manifest["profiles"][0]["mods"].append({
        "modRef": second["id"], "enabled": True, "priority": 20,
        "fomod": _fomod("2K"),
    })

    projected = build_interchange_schema_v2(manifest)

    graph = projected["interchangeSchema"]
    assert len(graph["archives"]) == 2
    assert {(item["fileName"], item["sizeBytes"]) for item in graph["archives"]} == {
        ("Example-12-34-1-2.7z", 123456),
        ("Example-12-35-1-2.7z", 123457),
    }
    assert validate_interchange_schema_v2(projected) == []


def test_schema_v2_preserves_activation_only_plugin_names_without_fabricating_order():
    manifest = _manifest()
    manifest["game"]["domain"] = "skyrimse"
    profile = manifest["profiles"][0]
    profile["pluginOrder"] = ["Ordered.esp"]
    profile["settings"]["pluginsTxt"] = "*Ordered.esp\n*ActivationOnly.esp\n"

    projected = build_interchange_schema_v2(manifest)
    rows = {item["fileName"]: item for item in projected["interchangeSchema"]["plugins"]
            if item["profileRef"] == profile["id"]}

    assert rows["Ordered.esp"]["order"] == 0
    assert rows["Ordered.esp"]["enabled"] is True
    assert rows["ActivationOnly.esp"]["order"] is None
    assert rows["ActivationOnly.esp"]["enabled"] is True
    assert validate_interchange_schema_v2(projected) == []


def test_schema_v2_plugin_projection_keeps_disabled_activation_only_and_shared_owners():
    manifest = _manifest()
    manifest["game"]["domain"] = "skyrimse"
    second_mod = json.loads(json.dumps(manifest["mods"][0]))
    second_mod["id"] = "second-owner"
    second_mod["pluginFiles"] = ["example.ESP"]
    manifest["mods"].append(second_mod)
    profile = manifest["profiles"][0]
    profile["pluginOrder"] = ["Example.esp", "Ordered.esp"]
    profile["settings"]["pluginsTxt"] = (
        "*Ordered.esp\n*ActivationOnly.esp\nDisabledOnly.esp\nactivationonly.esp\n"
    )

    graph = build_interchange_schema_v2(manifest)["interchangeSchema"]
    rows = {item["fileName"].casefold(): item for item in graph["plugins"]
            if item["profileRef"] == profile["id"]}

    assert rows["activationonly.esp"]["enabled"] is True
    assert rows["activationonly.esp"]["order"] is None
    assert rows["disabledonly.esp"]["enabled"] is False
    assert rows["disabledonly.esp"]["order"] is None
    assert set(rows["example.esp"]["ownerModRefs"]) == {
        "nexus-mod-12-file-34", "second-owner",
    }


def test_schema_v2_original_plugin_format_projects_bare_entries_as_enabled():
    manifest = _manifest()
    manifest["game"]["domain"] = "falloutnv"
    profile = manifest["profiles"][0]
    profile["pluginOrder"] = ["ActiveLegacy.esp", "DisabledLegacy.esp"]
    profile["settings"]["pluginsTxt"] = "ActiveLegacy.esp\n"

    projected = build_interchange_schema_v2(manifest)
    rows = {item["fileName"]: item for item in projected["interchangeSchema"]["plugins"]
            if item["profileRef"] == profile["id"]}

    assert rows["ActiveLegacy.esp"]["enabled"] is True
    assert rows["DisabledLegacy.esp"]["enabled"] is None
    assert rows["ActiveLegacy.esp"]["order"] == 0
    assert rows["DisabledLegacy.esp"]["order"] == 1
    assert validate_interchange_schema_v2(projected) == []


def test_schema_v2_different_module_config_hashes_create_distinct_install_variants():
    manifest = _manifest()
    first = manifest["profiles"][0]["mods"][0]["fomod"]
    second = deepcopy(first)
    second["moduleConfigSha256"] = "c" * 64
    manifest["profiles"][1]["mods"][0]["fomod"] = second
    graph = build_interchange_schema_v2(manifest)["interchangeSchema"]

    assert len(graph["archives"]) == 1
    assert len(graph["installVariants"]) == 2
    assert {item["archiveRef"] for item in graph["installVariants"]} == {graph["archives"][0]["id"]}
    assert {item["moduleConfigSha256"] for item in graph["installVariants"]} == {"b" * 64, "c" * 64}
    assert validate_interchange_schema_v2(build_interchange_schema_v2(manifest)) == []


def test_schema_v2_records_unbound_fomod_when_archive_metadata_is_excluded():
    manifest = _manifest()
    manifest["mods"][0]["archive"] = None
    graph = build_interchange_schema_v2(manifest)["interchangeSchema"]
    assert graph["archives"] == []
    assert graph["installVariants"]
    assert all(item["archiveRef"] is None for item in graph["installVariants"])
    assert all(item["identityState"] == "unbound" for item in graph["installVariants"])
    assert validate_interchange_schema_v2(build_interchange_schema_v2(manifest)) == []


def test_fomod_variant_binding_obeys_archive_parent_and_physical_metadata_child_switches():
    import logging
    from mo2_vortex_bridge.selection import apply_manifest_selection

    logger = logging.getLogger("test.fomod-archive-checkboxes")
    original = _manifest()
    hash_disabled = apply_manifest_selection(
        original, {"archive": True, "calculate_archive_file_hash": False,
                      "calculate_archive_file_size": True}, logger,
    )
    graph = build_interchange_schema_v2(hash_disabled)["interchangeSchema"]
    assert graph["archives"][0]["sizeBytes"] == 123456
    # Calculate Archive file Hash does not discard an already stored hash;
    # it only disables a new hashing pass when one is not already available.
    assert graph["archives"][0]["sha256"] == "a" * 64
    assert {variant["archiveIdentityStrength"] for variant in graph["installVariants"]} == {"content_hash"}
    assert {variant["identityState"] for variant in graph["installVariants"]} == {"bound"}

    no_existing_hash = deepcopy(original)
    no_existing_hash["mods"][0]["archive"].pop("sha256")
    size_only = apply_manifest_selection(
        no_existing_hash, {"archive": True, "calculate_archive_file_hash": False,
                        "calculate_archive_file_size": True}, logger,
    )
    size_graph = build_interchange_schema_v2(size_only)["interchangeSchema"]
    assert size_graph["archives"][0]["sha256"] is None
    assert {variant["archiveIdentityStrength"] for variant in size_graph["installVariants"]} == {"filename_size"}
    assert {variant["identityState"] for variant in size_graph["installVariants"]} == {"bound"}

    size_disabled = apply_manifest_selection(
        original, {"archive": True, "calculate_archive_file_hash": True,
                      "calculate_archive_file_size": False}, logger,
    )
    graph = build_interchange_schema_v2(size_disabled)["interchangeSchema"]
    assert graph["archives"][0]["sizeBytes"] is None
    assert graph["archives"][0]["sha256"] == "a" * 64
    assert {variant["archiveIdentityStrength"] for variant in graph["installVariants"]} == {"content_hash"}
    assert {variant["identityState"] for variant in graph["installVariants"]} == {"bound"}

    archive_disabled = apply_manifest_selection(
        original, {"archive": False, "calculate_archive_file_hash": True,
                      "calculate_archive_file_size": True}, logger,
    )
    graph = build_interchange_schema_v2(archive_disabled)["interchangeSchema"]
    assert graph["archives"] == []
    assert all(variant["archiveRef"] is None for variant in graph["installVariants"])
    assert {variant["identityState"] for variant in graph["installVariants"]} == {"unbound"}
