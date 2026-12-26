from __future__ import annotations

import pytest

from mo2_vortex_bridge import FORMAT_ID, SCHEMA_VERSION
from mo2_vortex_bridge.validation import ManifestValidationError, validate_manifest
from mo2_vortex_bridge.interchange_schema import ensure_interchange_schema_v2


def _valid_manifest() -> dict:
    manifest = {
        "format": FORMAT_ID,
        "schemaVersion": SCHEMA_VERSION,
        "package": {"id": "package-1", "name": "Package", "createdAt": "2026-12-18T00:00:00Z"},
        "game": {"domain": "skyrimse"},
        "source": {"manager": "mo2"},
        "mods": [],
        "profiles": [{"id": "profile-1", "name": "Profile", "manager": "mo2", "mods": []}],
    }
    ensure_interchange_schema_v2(manifest)
    return manifest


def test_profile_mods_membership_is_required_but_may_be_empty():
    manifest = _valid_manifest()
    assert validate_manifest(manifest) is manifest

    manifest["interchangeSchema"]["profiles"][0].pop("mods")
    with pytest.raises(ManifestValidationError, match=r"interchangeSchema\.profiles\[0\]\.mods is required"):
        validate_manifest(manifest)


def test_profile_mods_membership_must_be_an_array():
    manifest = _valid_manifest()
    manifest["interchangeSchema"]["profiles"][0]["mods"] = None
    with pytest.raises(ManifestValidationError, match=r"interchangeSchema\.profiles\[0\]\.mods must be an array"):
        validate_manifest(manifest)
