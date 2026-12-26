from __future__ import annotations

from copy import deepcopy
import hashlib

from mo2_vortex_bridge.bundle import create_bundle, read_bundle_contents
from mo2_vortex_bridge.dataset_enrichment import (
    capture_profile_order_layers,
    enrich_profile_data_dataset,
)
from mo2_vortex_bridge import FORMAT_ID, SCHEMA_VERSION


def _mod(mod_id: str, nexus_id: int, file_id: int, *, name: str | None = None):
    return {
        "id": mod_id,
        "name": name or mod_id.title(),
        "version": "1.0",
        "identifiers": {"nexusModId": nexus_id, "nexusFileId": file_id, "other": {}},
        "archive": {"fileName": f"{mod_id}.7z", "sizeBytes": 100 + file_id},
        "extensions": {"vortex": {"modRules": []}},
    }


def _manifest(prefix: str, mods: list[dict], relationships: list[dict] | None = None, layers=None):
    result = {
        "format": FORMAT_ID,
        "schemaVersion": SCHEMA_VERSION,
        "package": {"id": f"pkg-{prefix}", "name": f"{prefix} Dataset", "createdAt": "2026-12-19T00:00:00Z"},
        "game": {"domain": "skyrimse"},
        "source": {"manager": "vortex" if prefix == "source" else "mo2"},
        "mods": mods,
        "profiles": [{"id": f"profile-{prefix}", "name": f"{prefix} Profile", "manager": "mo2",
                      "mods": [{"modRef": item["id"], "enabled": True} for item in mods]}],
        "interchangeSchema": {"relationships": deepcopy(relationships or [])},
    }
    if layers is not None:
        result.setdefault("extensions", {}).setdefault("mmt", {})["orderLayers"] = deepcopy(layers)
    return result


def _rel(source: str, target: str, kind="after", variant=1, **extra):
    return {"sourceModRef": source, "targetModRef": target, "type": kind,
            "variant": variant, "origin": "test-source", "confidence": "preserved_test", **extra}


def test_dataset_enrichment_merges_missing_v1_and_v2_without_mutating_inputs():
    base_mods = [_mod("a", 10, 101), _mod("b", 20, 201), _mod("c", 30, 301)]
    incoming_mods = [_mod("x", 10, 101), _mod("y", 20, 201), _mod("z", 30, 301)]
    base = _manifest("base", base_mods, [_rel("a", "b", "after", 1)])
    incoming = _manifest(
        "source", incoming_mods,
        [_rel("x", "y", "after", 1), _rel("y", "z", "before", 1),
         _rel("x", "z", "conflicts", None)],
        {"variant1": [], "variant2": [_rel("z", "x", "after", 2,
            portableSourceReference={"fileExpression": "z.7z"},
            portableTargetReference={"fileExpression": "x.7z"},
            evidence={"kind": "shared_relative_file_paths_in_vortex_staging", "sharedPathCount": 3,
                      "inventoryStage": "post_install_vortex_staging"})], "conflicts": []},
    )
    base_before = deepcopy(base)
    incoming_before = deepcopy(incoming)

    merged, report = enrich_profile_data_dataset(
        base, incoming, base_sha256="a" * 64, supplemental_sha256="b" * 64,
        supplemental_source_type="vortex_profile",
    )

    assert base == base_before and incoming == incoming_before
    assert report["matchedMods"] == 3
    assert report["variant1Deduplicated"] == 1
    assert report["variant1Added"] == 1
    assert report["variant2Added"] == 1
    assert report["conflictsAdded"] == 1
    layers = merged["extensions"]["mmt"]["orderLayers"]
    assert {(item["sourceModRef"], item["targetModRef"], item["type"]) for item in layers["variant1"]} == {
        ("a", "b", "after"), ("b", "c", "before"),
    }
    assert layers["variant2"][0]["sourceModRef"] == "c"
    assert layers["variant2"][0]["targetModRef"] == "a"
    assert layers["conflicts"][0]["type"] == "conflicts"
    assert merged["extensions"]["mmt"]["datasetEnrichment"]["baseDataset"]["sha256"] == "a" * 64
    assert merged["package"]["id"] == "pkg-base"  # caller assigns fresh package identity


def test_variant1_opposite_direction_is_reported_and_not_replaced():
    base = _manifest("base", [_mod("a", 10, 101), _mod("b", 20, 201)], [_rel("a", "b", "before", 1)])
    incoming = _manifest("source", [_mod("x", 10, 101), _mod("y", 20, 201)], [_rel("x", "y", "after", 1)])
    merged, report = enrich_profile_data_dataset(
        base, incoming, base_sha256="a" * 64, supplemental_sha256="b" * 64,
        supplemental_source_type="vortex_collection",
    )
    assert report["variant1Added"] == 0
    assert len(report["variant1DirectionConflicts"]) == 1
    layer = merged["extensions"]["mmt"]["orderLayers"]["variant1"]
    assert len(layer) == 1 and layer[0]["type"] == "before"


def test_variant1_pair_suppresses_variant2_but_conflict_alone_does_not():
    base = _manifest("base", [_mod("a", 10, 101), _mod("b", 20, 201), _mod("c", 30, 301)],
                     [_rel("a", "b", "conflicts", None)])
    incoming = _manifest("source", [_mod("x", 10, 101), _mod("y", 20, 201), _mod("z", 30, 301)],
                         [_rel("x", "y", "after", 1)],
                         {"variant1": [], "variant2": [
                             _rel("x", "y", "after", 2),
                             _rel("z", "x", "after", 2),
                         ], "conflicts": []})
    merged, report = enrich_profile_data_dataset(
        base, incoming, base_sha256="a" * 64, supplemental_sha256="b" * 64,
        supplemental_source_type="vortex_profile",
    )
    layers = merged["extensions"]["mmt"]["orderLayers"]
    assert report["variant2SuppressedByVariant1"] == 1
    assert report["variant2Added"] == 1
    assert [(item["sourceModRef"], item["targetModRef"]) for item in layers["variant2"]] == [("c", "a")]
    assert layers["conflicts"][0]["type"] == "conflicts"


def test_ambiguous_mod_identity_does_not_guess_relationship_endpoints():
    base = _manifest("base", [_mod("a1", 10, 101), _mod("a2", 10, 101), _mod("b", 20, 201)])
    incoming = _manifest("source", [_mod("x", 10, 101), _mod("y", 20, 201)], [_rel("x", "y")])
    merged, report = enrich_profile_data_dataset(
        base, incoming, base_sha256="a" * 64, supplemental_sha256="b" * 64,
        supplemental_source_type="vortex_profile",
    )
    assert report["ambiguousMods"] == 1
    assert report["variant1Unresolved"] == 1
    assert merged["extensions"]["mmt"]["orderLayers"]["variant1"] == []


def test_unmatched_and_cross_game_datasets_are_fail_closed():
    base = _manifest("base", [_mod("a", 10, 101)])
    incoming = _manifest("source", [_mod("x", 20, 201)], [_rel("x", "x")])
    merged, report = enrich_profile_data_dataset(
        base, incoming, base_sha256="a" * 64, supplemental_sha256="b" * 64,
        supplemental_source_type="vortex_profile",
    )
    assert report["unmatchedMods"] == 1
    assert report["variant1Unresolved"] == 1
    incoming["game"]["domain"] = "fallout4"
    try:
        enrich_profile_data_dataset(
            base, incoming, base_sha256="a" * 64, supplemental_sha256="b" * 64,
            supplemental_source_type="vortex_profile",
        )
    except ValueError as exc:
        assert "same known game domain" in str(exc)
    else:
        raise AssertionError("cross-game enrichment must be rejected")


def test_vortex_profile_capture_keeps_only_portable_verified_rules():
    feature = {"mmtProfileRelationships": {"profileTransfers": {
        "transfer-1": {"rules": [
            {"type": "after", "variant": 2, "sourceModRef": "local-a", "targetModRef": "local-b",
             "origin": "staging", "confidence": "verified_target_staging_overlap",
             "portableSourceReference": {"fileMD5": "aaa", "fileExpression": "a.7z"},
             "portableTargetReference": {"fileMD5": "bbb", "fileExpression": "b.7z"},
             "sourceInstallationPath": "C:/Vortex/mods/game/a",
             "evidence": {"kind": "shared_relative_file_paths_in_vortex_staging", "sharedPathCount": 2,
                          "inventoryStage": "post_install_vortex_staging", "samplePaths": ["meshes/a.nif"]}},
            {"type": "after", "variant": 2, "confidence": "unverified", 
             "portableSourceReference": {"fileExpression": "x.7z"},
             "portableTargetReference": {"fileExpression": "y.7z"}},
        ]}
    }}}
    captured = capture_profile_order_layers(feature)
    assert len(captured["variant2"]) == 1
    rule = captured["variant2"][0]
    assert rule["portableSourceReference"]["fileMD5"] == "aaa"
    assert "sourceModRef" not in rule and "targetModRef" not in rule
    assert "sourceInstallationPath" not in rule


def test_schema_builder_projects_mmt_layers_into_relationship_table(tmp_path):
    manifest = _manifest("base", [_mod("a", 10, 101), _mod("b", 20, 201)])
    manifest["extensions"] = {"mmt": {"orderLayers": {
        "variant1": [], "variant2": [_rel("a", "b", "after", 2,
            origin="post-install", confidence="verified_target_staging_overlap",
            evidence={"kind": "shared_relative_file_paths_in_vortex_staging", "sharedPathCount": 1})],
        "conflicts": [],
    }}}
    target = tmp_path / "layers.json"
    create_bundle(target, manifest, text_format=True)
    reread, _ = read_bundle_contents(target)
    matching = [item for item in reread["interchangeSchema"]["relationships"] if item.get("variant") == 2]
    assert len(matching) == 1
    assert matching[0]["sourceModRef"] == "a"
    assert matching[0]["targetModRef"] == "b"
    assert matching[0]["origin"] == "post-install"


def test_enrichment_ui_and_worker_are_non_destructive_and_english_first():
    from inspect import getsource
    from mo2_vortex_bridge.collection_gui import CollectionTransferPanel
    page = getsource(CollectionTransferPanel._build_export_page)
    start = getsource(CollectionTransferPanel._start_export_worker)
    worker = getsource(CollectionTransferPanel._export_bundle_worker)
    assert "export_base_dataset_path_var" in page
    assert "_browse_export_base_dataset" in page
    assert "base_dataset" in start and "must be a new file" in start
    assert "base_dataset_path" in worker
    assert "TemporaryDirectory(prefix=\"mmt-dataset-enrichment-\")" in worker
    assert "enrich_profile_data_dataset" in worker
    assert "collectionModFiles" in worker
    assert "The selected base file" in worker


def test_worker_creates_new_enriched_dataset_and_keeps_base_bytes_unchanged(tmp_path, monkeypatch):
    import logging
    from types import SimpleNamespace
    import mo2_vortex_bridge.collection_gui as collection_gui

    base_path = tmp_path / "base.json"
    output_path = tmp_path / "enriched.json"
    base_manifest = _manifest("base", [_mod("a", 10, 101), _mod("b", 20, 201)])
    create_bundle(base_path, base_manifest, text_format=True)
    original_base_bytes = base_path.read_bytes()
    supplemental_manifest = _manifest("source", [_mod("x", 10, 101), _mod("y", 20, 201)])
    supplemental_manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [
        {"type": "after", "reference": {"modRef": "y"}},
    ]

    def fake_export(_state, _game, _profile, output, logger, _selection, *, source_root=None, progress_callback=None):
        create_bundle(output, supplemental_manifest, text_format=True)
        return {"mods": 2, "integrity": "verified"}

    monkeypatch.setattr(collection_gui, "export_vortex_profile_as_collection_bundle", fake_export)
    panel = SimpleNamespace(collections_directory=tmp_path)
    context = SimpleNamespace(
        operation_details={}, logger=logging.getLogger("test-dataset-enrichment-worker"),
        progress=lambda *_args, **_kwargs: None, cancel_cleanup_paths=[],
    )
    result = collection_gui.CollectionTransferPanel._export_bundle_worker(
        panel, context, "vortex_profile", str(output_path), {"mod_rules": True},
        {"persistent": {}}, None, "skyrimse", "profile-source", "",
        "", "", "", "", False, "", str(base_path),
    )

    assert output_path.is_file()
    assert base_path.read_bytes() == original_base_bytes
    merged, _extras = read_bundle_contents(output_path)
    assert merged["package"]["id"] != base_manifest["package"]["id"]
    assert merged["package"]["name"].endswith("(enriched)")
    assert len(merged["extensions"]["mmt"]["orderLayers"]["variant1"]) == 1
    assert result["destination"] == "Enriched Profile Data JSON"
    assert result["datasetEnrichment"]["variant1Added"] == 1


def test_worker_copies_base_mod_files_sidecar_without_changing_original(tmp_path, monkeypatch):
    import logging
    from types import SimpleNamespace
    import mo2_vortex_bridge.collection_gui as collection_gui

    base_path = tmp_path / "base.json"
    base_sidecar = tmp_path / "base.mods.zip"
    base_sidecar.write_bytes(b"trusted-base-sidecar")
    output_path = tmp_path / "enriched.json"
    base_manifest = _manifest("base", [_mod("a", 10, 101), _mod("b", 20, 201)])
    base_manifest["extensions"] = {"collectionModFiles": {
        "fileName": base_sidecar.name, "sha256": hashlib.sha256(base_sidecar.read_bytes()).hexdigest(),
        "sizeBytes": base_sidecar.stat().st_size,
    }}
    create_bundle(base_path, base_manifest, text_format=True)
    original_base_bytes = base_path.read_bytes()
    original_sidecar_bytes = base_sidecar.read_bytes()
    supplemental_manifest = _manifest("source", [_mod("x", 10, 101), _mod("y", 20, 201)])
    supplemental_manifest["mods"][0]["extensions"]["vortex"]["modRules"] = [
        {"type": "after", "reference": {"modRef": "y"}},
    ]

    def fake_export(_state, _game, _profile, output, logger, _selection, *, source_root=None, progress_callback=None):
        create_bundle(output, supplemental_manifest, text_format=True)
        return {"mods": 2, "integrity": "verified"}

    monkeypatch.setattr(collection_gui, "export_vortex_profile_as_collection_bundle", fake_export)
    panel = SimpleNamespace(collections_directory=tmp_path)
    context = SimpleNamespace(
        operation_details={}, logger=logging.getLogger("test-dataset-enrichment-sidecar"),
        progress=lambda *_args, **_kwargs: None, cancel_cleanup_paths=[],
    )
    collection_gui.CollectionTransferPanel._export_bundle_worker(
        panel, context, "vortex_profile", str(output_path), {"mod_rules": True},
        {"persistent": {}}, None, "skyrimse", "profile-source", "",
        "", "", "", "", False, "", str(base_path),
    )
    new_sidecar = tmp_path / "enriched.mods.zip"
    assert new_sidecar.read_bytes() == original_sidecar_bytes
    assert base_path.read_bytes() == original_base_bytes
    assert base_sidecar.read_bytes() == original_sidecar_bytes
    merged, _extras = read_bundle_contents(output_path)
    metadata = merged["extensions"]["collectionModFiles"]
    assert metadata["fileName"] == new_sidecar.name
    assert metadata["sha256"] == hashlib.sha256(original_sidecar_bytes).hexdigest()
    assert metadata["sizeBytes"] == len(original_sidecar_bytes)


def test_worker_rejects_same_base_output_and_mod_file_sidecar_changes(tmp_path):
    import logging
    from types import SimpleNamespace
    import pytest
    from mo2_vortex_bridge.collection_gui import CollectionTransferError, CollectionTransferPanel

    base_path = tmp_path / "base.json"
    create_bundle(base_path, _manifest("base", [_mod("a", 10, 101)]), text_format=True)
    panel = SimpleNamespace(collections_directory=tmp_path)
    context = SimpleNamespace(operation_details={}, logger=logging.getLogger("test-dataset-enrichment-reject"), progress=None)
    with pytest.raises(CollectionTransferError, match="new file"):
        CollectionTransferPanel._export_bundle_worker(
            panel, context, "vortex_profile", str(base_path), {"mod_rules": True},
            {"persistent": {}}, None, "skyrimse", "profile-source", "",
            "", "", "", "", False, "", str(base_path),
        )
    with pytest.raises(CollectionTransferError, match="preserves the base dataset"):
        CollectionTransferPanel._export_bundle_worker(
            panel, context, "vortex_profile", str(tmp_path / "new.json"), {"mod_rules": True},
            {"persistent": {}}, None, "skyrimse", "profile-source", "",
            "", "", "", "", True, str(tmp_path / "new.mods.zip"), str(base_path),
        )
