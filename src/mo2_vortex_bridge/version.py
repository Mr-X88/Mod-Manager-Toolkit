"""Application identity and release version.

For a redistributed fork, set APP_MODIFICATION_LABEL to a clear notice such as
"Modified version by Example Maintainer — 2026-12-13". See FORKING.md.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.

APP_NAME = "Mod Manager Toolkit"
APP_VERSION = "0.120"
APP_MODIFICATION_LABEL = ""


def app_display_name() -> str:
    label = str(APP_MODIFICATION_LABEL or "").strip()
    return f"{APP_NAME} — {label}" if label else APP_NAME
