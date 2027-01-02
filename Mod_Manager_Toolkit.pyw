"""Windows double-click launcher for the Mod Manager Toolkit.

The .pyw extension starts the GUI with pythonw.exe, so no console window or
separate py.exe launcher window is required. All application functionality,
including the optional direct Vortex database dependency check, stays in the
same application entry point.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
SOURCE_DIRECTORY = PROJECT_ROOT / "src"
source_text = str(SOURCE_DIRECTORY)
if source_text not in sys.path:
    sys.path.insert(0, source_text)

if __name__ == "__main__":
    from mo2_vortex_bridge.app_paths import prepare_standalone
    prepare_standalone()

    if len(sys.argv) == 3 and sys.argv[1] == "--self-test":
        from mo2_vortex_bridge.self_test import run_self_test
        raise SystemExit(run_self_test(sys.argv[2]))

    # Windows may have a broken .pyw file association that starts python.exe
    # instead of pythonw.exe. Re-launch silently before importing the GUI.
    from mo2_vortex_bridge.windows_launcher import relaunch_with_pythonw_if_needed  # noqa: E402
    if relaunch_with_pythonw_if_needed(script_path=__file__, argv=sys.argv[1:]):
        raise SystemExit(0)

    from mo2_vortex_bridge.gui import main  # noqa: E402
    raise SystemExit(main())
