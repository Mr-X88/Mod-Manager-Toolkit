from __future__ import annotations

import logging

from mo2_vortex_bridge.collection_transfer import _manifest_record_vortex_attributes, _native_collection_mod_from_manifest_record
from mo2_vortex_bridge.selection import _matching_identity_from_manifest_mod
from mo2_vortex_bridge.wabbajack import xxhash64_base64

LOGGER = logging.getLogger("test.archive-metadata-roundtrip-integrity")
LOGGER.addHandler(logging.NullHandler())


def test_profile_transfer_sidecar_captures_canonical_wabbajack_archive_hash():
    expected = xxhash64_base64(b"sidecar wabbajack archive")
    mod = {
        "name": "Wabbajack Mod",
        "archive": {"fileName": "mod.7z", "sizeBytes": 1234, "hash": expected},
    }

    identity = _matching_identity_from_manifest_mod(mod)

    assert identity["archive_hash"] == expected
    assert identity["archive_file_size"] == 1234


def test_native_collection_source_file_size_prefers_exact_archive_size_bytes():
    record = {
        "id": "mod-1", "name": "Example Mod", "version": "1.0",
        "archive": {"fileName": "example.zip", "sizeBytes": 250246},
        "metadata": {"fileSize": 250240},
        "source": {"kind": "manual"},
    }

    native = _native_collection_mod_from_manifest_record(record, "skyrimse")

    assert native["source"]["fileSize"] == 250246


def test_native_collection_source_file_size_falls_back_to_metadata_only_when_archive_size_missing():
    record = {
        "id": "mod-1", "name": "Example Mod", "version": "1.0",
        "archive": {"fileName": "example.zip", "sizeBytes": None},
        "metadata": {"fileSize": 250240},
        "source": {"kind": "manual"},
    }

    native = _native_collection_mod_from_manifest_record(record, "skyrimse")

    assert native["source"]["fileSize"] == 250240


def test_vortex_collection_attributes_prefers_exact_archive_size_bytes():
    record = {
        "name": "Example Mod",
        "archive": {"fileName": "example.zip", "sizeBytes": 250246},
        "extensions": {"vortex": {
            "modAttributes": {},
            "downloadMetadata": {"modInfo": {"meta": {"fileSizeBytes": 250240}}},
        }},
    }

    attrs = _manifest_record_vortex_attributes(record)

    assert attrs["fileSize"] == 250246


def test_vortex_collection_attributes_override_stale_filename_and_size_with_paired_archive_record():
    record = {
        "name": "Example Mod",
        "archive": {"fileName": "physical-name.zip", "sizeBytes": 250246},
        "extensions": {"vortex": {
            "modAttributes": {"fileName": "stale-name.zip", "fileSize": 250240},
            "downloadMetadata": {"modInfo": {"meta": {"fileSizeBytes": 250240}}},
        }},
    }

    attrs = _manifest_record_vortex_attributes(record)

    assert attrs["fileName"] == "physical-name.zip"
    assert attrs["fileSize"] == 250246
