# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from mo2_vortex_bridge.vortex_files import _find_seven_zip_executable


def _clear_seven_zip_environment(monkeypatch, root: Path) -> None:
    monkeypatch.setenv("ProgramW6432", "")
    monkeypatch.setenv("ProgramFiles", str(root))
    monkeypatch.setenv("ProgramFiles(x86)", "")
    monkeypatch.setenv("LOCALAPPDATA", str(root / "LocalAppData"))
    if os.name == "nt":
        # A 7-Zip that is installed on this PC is also found through the registry.
        import winreg

        def no_key(*_args, **_kwargs):
            raise FileNotFoundError

        monkeypatch.setattr(winreg, "OpenKey", no_key)


def test_finds_cli_beside_7zfm_in_program_files(monkeypatch, tmp_path):
    install = tmp_path / "Program Files" / "7-Zip"
    install.mkdir(parents=True)
    gui = install / "7zFM.exe"
    cli = install / "7z.exe"
    gui.write_bytes(b"gui")
    cli.write_bytes(b"cli")
    _clear_seven_zip_environment(monkeypatch, tmp_path / "Program Files Root")
    # Use the actual ProgramFiles root containing the 7-Zip installation.
    monkeypatch.setenv("ProgramFiles", str(install.parent))

    with patch("mo2_vortex_bridge.vortex_files.shutil.which", return_value=None):
        found = _find_seven_zip_executable()

    assert found == str(cli.resolve())
    assert Path(found).name.casefold() == "7z.exe"


def test_finds_sibling_cli_when_only_7zfm_is_exposed_on_path(monkeypatch, tmp_path):
    install = tmp_path / "custom" / "7-Zip"
    install.mkdir(parents=True)
    gui = install / "7zFM.exe"
    cli = install / "7z.exe"
    gui.write_bytes(b"gui")
    cli.write_bytes(b"cli")
    _clear_seven_zip_environment(monkeypatch, tmp_path / "unrelated")

    def fake_which(name: str):
        return str(gui) if name.casefold() in {"7zfm", "7zfm.exe"} else None

    with patch("mo2_vortex_bridge.vortex_files.shutil.which", side_effect=fake_which):
        found = _find_seven_zip_executable()

    assert found == str(cli.resolve())


def test_does_not_invoke_gui_when_sibling_cli_is_missing(monkeypatch, tmp_path):
    install = tmp_path / "Program Files" / "7-Zip"
    install.mkdir(parents=True)
    (install / "7zFM.exe").write_bytes(b"gui")
    _clear_seven_zip_environment(monkeypatch, install.parent)

    with patch("mo2_vortex_bridge.vortex_files.shutil.which", return_value=None):
        assert _find_seven_zip_executable() is None
