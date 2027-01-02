"""Check that a built package is complete: ``--self-test <result.json>``."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import importlib
import json
from pathlib import Path
import pkgutil
import traceback
from typing import Any

from .app_paths import data_root, is_standalone, package_data, resource_root
from .version import APP_VERSION

SWITCH = "--self-test"


def run_self_test(result_path: str | Path) -> int:
    """Load every module, the language files and the main window. Reads no mod manager data."""
    result: dict[str, Any] = {"version": APP_VERSION, "standalone": is_standalone(), "ok": False}
    try:
        package = importlib.import_module(__package__)
        names = sorted(item.name for item in pkgutil.iter_modules(package.__path__))
        for name in names:
            importlib.import_module(f"{__package__}.{name}")
        result["modules"] = len(names)
        result["languages"] = len(list((resource_root() / "languages").glob("*.json")))
        result["dataFiles"] = all(package_data(name).read_bytes() for name in ("mmt.ico", "ssevss-file-id-map.json"))
        result["database"] = importlib.import_module("plyvel_next").__name__
        result["dataBesideProgram"] = not is_standalone() or data_root() != resource_root()

        from . import gui
        gui.configure_localization(gui._load_language_files(resource_root() / "languages"), "en")
        app = gui.VortexTransferApp()
        try:
            app.withdraw()
            app.update()
            result["title"] = app.title()
        finally:
            app.destroy()
        result["ok"] = bool(names and result["languages"] and result["dataBesideProgram"])
    except Exception:
        result["error"] = traceback.format_exc()
    Path(result_path).write_text(json.dumps(result, indent=2), encoding="utf-8")
    return 0 if result["ok"] else 1
