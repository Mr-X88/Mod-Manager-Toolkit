"""Selecting Wabbajack in its launcher folder, and the shared Vortex database label."""
from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from mo2_vortex_bridge.collection_gui import CollectionTransferPanel
from mo2_vortex_bridge.wabbajack import resolve_wabbajack_cli

ROOT = Path(__file__).resolve().parents[1]
LANGUAGES = sorted((ROOT / "languages").glob("*.json"))


@pytest.fixture(autouse=True)
def no_cli_on_path(monkeypatch) -> None:
    monkeypatch.setattr("mo2_vortex_bridge.wabbajack.shutil.which", lambda _name: None)


def _launcher_folder(root: Path, *versions: str) -> dict[str, Path]:
    """Build the folder as the Wabbajack launcher leaves it."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "Wabbajack.exe").write_bytes(b"launcher")
    (root / "Downloads").mkdir()
    programs = {}
    for version in versions:
        cli = root / version / "cli" / "wabbajack-cli.exe"
        cli.parent.mkdir(parents=True)
        cli.write_bytes(b"cli")
        (root / version / "Wabbajack.exe").write_bytes(b"gui")
        programs[version] = cli.resolve()
    return programs


@pytest.mark.parametrize("selection", ["Wabbajack.exe", "wabbajack-cli.bat", ""])
def test_launcher_folder_selection_finds_the_cli(tmp_path, selection) -> None:
    root = tmp_path / "Skyrim SE & Töols" / "Wabbajack"
    cli = _launcher_folder(root, "4.3.2.2")["4.3.2.2"]
    (root / "wabbajack-cli.bat").write_text(f'"{cli}" %*', encoding="utf-8")

    command, working_dir = resolve_wabbajack_cli(root / selection)

    assert command == [str(cli)]
    assert working_dir == cli.parent


def test_newest_version_is_compared_as_numbers(tmp_path) -> None:
    programs = _launcher_folder(tmp_path / "W", "4.3.9.0", "4.3.10.0")
    assert resolve_wabbajack_cli(tmp_path / "W" / "Wabbajack.exe")[0] == [str(programs["4.3.10.0"])]


def test_batch_file_decides_which_version_is_used(tmp_path) -> None:
    root = tmp_path / "W"
    programs = _launcher_folder(root, "4.3.1.0", "4.3.2.2")
    batch = root / "wabbajack-cli.bat"
    batch.write_text('@echo off\r\n"%~dp0\\4.3.1.0\\cli\\wabbajack-cli.exe" %*\r\n', encoding="utf-8")
    assert resolve_wabbajack_cli(batch)[0] == [str(programs["4.3.1.0"])]


def test_outdated_batch_file_falls_back_to_the_installed_version(tmp_path) -> None:
    root = tmp_path / "W"
    cli = _launcher_folder(root, "4.3.2.2")["4.3.2.2"]
    batch = root / "wabbajack-cli.bat"
    batch.write_text(f'"{root / "4.0.0.0" / "cli" / "wabbajack-cli.exe"}" %*', encoding="utf-8")
    assert resolve_wabbajack_cli(batch)[0] == [str(cli)]


@pytest.mark.parametrize("content", ["", "format_everything.exe %*"])
def test_batch_file_itself_is_never_started(tmp_path, content) -> None:
    batch = tmp_path / "wabbajack-cli.bat"
    batch.write_text(content, encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="Wabbajack CLI not found"):
        resolve_wabbajack_cli(batch)


@pytest.mark.parametrize("path", LANGUAGES, ids=lambda path: path.stem)
def test_database_label_and_cli_texts(path) -> None:
    def find(node, key):
        if isinstance(node, dict):
            if key in node:
                return node[key]
            for value in node.values():
                found = find(value, key)
                if found is not None:
                    return found
        return None

    data = json.loads(path.read_text(encoding="utf-8"))
    label = find(data, "collection_access_direct")
    assert label == find(data, "vortex_access_method_direct")
    assert "LevelDB" in label and " – " in label
    assert "state.v2" not in label
    warning = find(data, "wj_cli_missing_warning")
    assert "{steps}" in warning and "Wabbajack" in warning and "wabbajack-cli.bat" not in warning


def test_direct_database_is_first_and_preselected_in_collections() -> None:
    assert next(iter(CollectionTransferPanel._ACCESS_CHOICES)) == "direct_db"
    source = inspect.getsource(CollectionTransferPanel.__init__)
    assert 'self.access_method_var = tk.StringVar(value="direct_db")' in source
    assert 'self.target_vortex_read_method_var = tk.StringVar(value="direct_db")' in source


@pytest.mark.parametrize("registered", ["{root}/4.3.2.2/Wabbajack.exe", "{root}/4.0.0.1/Wabbajack.exe", "{root}/Wabbajack.exe"])
def test_installed_wabbajack_is_detected(tmp_path, monkeypatch, registered) -> None:
    """Also when Windows still names a version that an update has removed."""
    from mo2_vortex_bridge import wabbajack
    root = tmp_path / "Skyrim SE" / "Wabbajack"
    _launcher_folder(root, "4.3.2.2")
    monkeypatch.setattr(wabbajack, "_registered_wabbajack_files", lambda: [Path(registered.format(root=root))])
    assert wabbajack.find_wabbajack() == root / "Wabbajack.exe"


def test_wabbajack_without_its_cli_is_not_detected(tmp_path, monkeypatch) -> None:
    from mo2_vortex_bridge import wabbajack
    _launcher_folder(tmp_path / "W")
    monkeypatch.setenv("SystemDrive", str(tmp_path / "none"))
    monkeypatch.setattr(wabbajack, "_registered_wabbajack_files", lambda: [tmp_path / "W" / "Wabbajack.exe"])
    assert wabbajack.find_wabbajack() is None


def test_registered_program_is_read_from_the_open_command(monkeypatch) -> None:
    winreg = pytest.importorskip("winreg")
    from mo2_vortex_bridge import wabbajack
    commands = {"Wabbajack.ModList": r'"D:\Test Data\Wabbajack\4.3.2.2\Wabbajack.exe" "%1"'}

    def query(_root, name):
        if name.split("\\")[0] not in commands:
            raise FileNotFoundError(name)
        return commands[name.split("\\")[0]]
    monkeypatch.setattr(winreg, "QueryValue", query)
    assert wabbajack._registered_wabbajack_files() == [Path(r"D:\Test Data\Wabbajack\4.3.2.2\Wabbajack.exe")]


def test_import_uses_the_installed_wabbajack(monkeypatch) -> None:
    from mo2_vortex_bridge import wabbajack
    monkeypatch.setattr(wabbajack, "find_wabbajack", lambda: None)
    assert CollectionTransferPanel._installed_wabbajack() == ""
    monkeypatch.setattr(wabbajack, "find_wabbajack", lambda: Path("found.exe"))
    assert CollectionTransferPanel._installed_wabbajack() == "found.exe"
