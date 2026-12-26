"""Mod Manager Toolkit, Phase 1 core."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.

from .version import APP_NAME, APP_VERSION, APP_MODIFICATION_LABEL, app_display_name

__version__ = APP_VERSION
FORMAT_ID = "mo2-vortex-transfer-bundle"
SCHEMA_VERSION = "2.0.0"

from .bundle import BundleError, create_bundle, inspect_bundle, validate_bundle
from .validation import ManifestValidationError, validate_manifest

__all__ = [
    "APP_NAME",
    "APP_VERSION",
    "APP_MODIFICATION_LABEL",
    "app_display_name",
    "BundleError",
    "ManifestValidationError",
    "create_bundle",
    "inspect_bundle",
    "validate_bundle",
    "validate_manifest",
]
