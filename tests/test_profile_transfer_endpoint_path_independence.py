# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import mo2_vortex_bridge.gui as gui_module
from mo2_vortex_bridge.gui import VortexTransferApp
from mo2_vortex_bridge.transfer_gui import ProfileTransferDialog


class _Var:
    def __init__(self, value: str = "") -> None:
        self.value = value

    def get(self) -> str:
        return self.value

    def set(self, value: str) -> None:
        self.value = value


class _Widget:
    def __init__(self) -> None:
        self.configured = []
        self.values = {}

    def configure(self, **kwargs) -> None:
        self.configured.append(kwargs)

    def __setitem__(self, key, value) -> None:
        self.values[key] = value


def _fake_transfer(*, source_path: str, target_path: str):
    transfer = SimpleNamespace(
        source_manager_paths={"Vortex": source_path},
        target_manager_paths={"Vortex": target_path},
        source_path_var=_Var(source_path),
        target_path_var=_Var(target_path),
        source_scan={"instance": "source-old"},
        source_state={"instance": "source-old"},
        source_snapshot={"instance": "source-old"},
        source_profiles={"old-profile": "Old profile"},
        source_games={"skyrimse": "Skyrim SE"},
        profile_combo=_Widget(),
        game_combo=_Widget(),
        _target_folder_resolution=("old-selected", "old-resolved"),
        _direction=lambda: ("Vortex", "Vortex"),
    )
    return transfer


def _fake_app(transfer, shared_path: str):
    return SimpleNamespace(
        _syncing_vortex_paths=False,
        shared_vortex_user_data_path=shared_path,
        shared_vortex_user_data_explicit=False,
        backup_manager_paths={"Vortex": shared_path},
        import_target_paths={"Vortex": shared_path},
        backup_manager_var=_Var("MO2"),
        backup_root_var=_Var(""),
        import_target_manager_var=_Var("MO2"),
        import_target_path_var=_Var(""),
        user_data_var=_Var(shared_path),
        transfer_panel=transfer,
        collection_panel=None,
    )


def _patch_vortex_root_validation(monkeypatch) -> None:
    monkeypatch.setattr(
        gui_module, "resolve_vortex_user_data_folder",
        lambda raw: Path(raw).expanduser().resolve(),
    )
    monkeypatch.setattr(gui_module, "is_vortex_user_data_folder", lambda _path: True)


def test_vortex_to_vortex_source_path_change_does_not_change_destination(monkeypatch, tmp_path):
    _patch_vortex_root_validation(monkeypatch)
    source_old = tmp_path / "VortexSourceOld"
    source_new = tmp_path / "VortexSourceNew"
    target_old = tmp_path / "VortexDestination"
    transfer = _fake_transfer(source_path=str(source_old), target_path=str(target_old))
    # Simulate the StringVar already having the new text when its trace fires.
    transfer.source_path_var.set(str(source_new))
    app = _fake_app(transfer, str(source_new))

    resolved = VortexTransferApp._remember_vortex_user_data(
        app, str(source_new), origin="transfer_source",
    )

    assert resolved == source_new.resolve()
    assert transfer.source_path_var.get() == str(source_new.resolve())
    assert transfer.target_path_var.get() == str(target_old)
    assert transfer.source_manager_paths["Vortex"] == str(source_new.resolve())
    assert transfer.target_manager_paths["Vortex"] == str(target_old)
    assert transfer.source_scan is None
    assert transfer.source_state is None
    assert transfer.source_snapshot is None
    assert transfer.source_profiles == {}
    assert transfer.source_games == {}


def test_vortex_to_vortex_destination_path_change_does_not_change_source(monkeypatch, tmp_path):
    _patch_vortex_root_validation(monkeypatch)
    source_old = tmp_path / "VortexSource"
    target_old = tmp_path / "VortexTargetOld"
    target_new = tmp_path / "VortexTargetNew"
    transfer = _fake_transfer(source_path=str(source_old), target_path=str(target_old))
    transfer.target_path_var.set(str(target_new))
    app = _fake_app(transfer, str(target_new))

    resolved = VortexTransferApp._remember_vortex_user_data(
        app, str(target_new), origin="transfer_target",
    )

    assert resolved == target_new.resolve()
    assert transfer.source_path_var.get() == str(source_old)
    assert transfer.target_path_var.get() == str(target_new.resolve())
    assert transfer.source_manager_paths["Vortex"] == str(source_old)
    assert transfer.target_manager_paths["Vortex"] == str(target_new.resolve())
    assert transfer.source_scan == {"instance": "source-old"}
    assert transfer.source_state == {"instance": "source-old"}
    assert transfer.source_snapshot == {"instance": "source-old"}
    assert transfer._target_folder_resolution is None


def test_generic_vortex_default_change_does_not_overwrite_transfer_endpoints(monkeypatch, tmp_path):
    _patch_vortex_root_validation(monkeypatch)
    source = tmp_path / "VortexSource"
    target = tmp_path / "VortexTarget"
    generic = tmp_path / "GenericDefault"
    transfer = _fake_transfer(source_path=str(source), target_path=str(target))
    app = _fake_app(transfer, str(generic))

    VortexTransferApp._remember_vortex_user_data(
        app, str(generic), origin="profile_data",
    )

    assert transfer.source_path_var.get() == str(source)
    assert transfer.target_path_var.get() == str(target)
    assert transfer.source_manager_paths["Vortex"] == str(source)
    assert transfer.target_manager_paths["Vortex"] == str(target)


def test_same_manager_initial_paths_keep_mo2_source_and_destination_independent():
    source_paths = {"MO2": r"D:\TestData\MO2-Source"}
    target_paths = {"MO2": r"E:\TestData\MO2-Destination"}

    assert ProfileTransferDialog.resolve_initial_paths(
        "mo2_to_mo2", source_paths, target_paths,
    ) == (r"D:\TestData\MO2-Source", r"E:\TestData\MO2-Destination")


def test_same_manager_initial_paths_keep_vortex_source_and_destination_independent():
    source_paths = {"Vortex": r"D:\TestData\Vortex-Source"}
    target_paths = {"Vortex": r"E:\TestData\Vortex-Destination"}

    assert ProfileTransferDialog.resolve_initial_paths(
        "vortex_to_vortex", source_paths, target_paths,
    ) == (r"D:\TestData\Vortex-Source", r"E:\TestData\Vortex-Destination")


def test_mo2_to_mo2_browse_source_does_not_change_destination(monkeypatch, tmp_path):
    from mo2_vortex_bridge import transfer_gui as transfer_gui_module

    source = tmp_path / "MO2-Source"
    target = tmp_path / "MO2-Destination"
    source.mkdir()
    target.mkdir()
    transfer = SimpleNamespace(
        _t=lambda key: key,
        _direction=lambda: ("MO2", "MO2"),
        source_path_var=_Var(str(tmp_path / "old-source")),
        target_path_var=_Var(str(target)),
        source_manager_paths={"MO2": str(tmp_path / "old-source")},
        target_manager_paths={"MO2": str(target)},
        source_scan={"old": True},
        source_state={"old": True},
        source_snapshot={"old": True},
        mo2_info={"old": True},
        mo2_game_identity=object(),
        source_profiles={"old": "profile"},
        profile_combo=_Widget(),
    )
    monkeypatch.setattr(transfer_gui_module.filedialog, "askdirectory", lambda **_kwargs: str(source))

    ProfileTransferDialog._browse_source(transfer)

    assert transfer.source_path_var.get() == str(source.resolve())
    assert transfer.target_path_var.get() == str(target)
    assert transfer.source_manager_paths["MO2"] == str(source.resolve())
    assert transfer.target_manager_paths["MO2"] == str(target)
    assert transfer.source_scan is None
    assert transfer.source_state is None
    assert transfer.source_snapshot is None
    assert transfer.mo2_info is None
    assert transfer.mo2_game_identity is None
    assert transfer.source_profiles == {}


def test_mo2_to_mo2_browse_destination_does_not_change_source(monkeypatch, tmp_path):
    from mo2_vortex_bridge import transfer_gui as transfer_gui_module

    source = tmp_path / "MO2-Source"
    target = tmp_path / "MO2-Destination"
    source.mkdir()
    target.mkdir()
    transfer = SimpleNamespace(
        _t=lambda key: key,
        _direction=lambda: ("MO2", "MO2"),
        _selected_vortex_instance_number=lambda: 1,
        source_path_var=_Var(str(source)),
        target_path_var=_Var(str(tmp_path / "old-target")),
        source_manager_paths={"MO2": str(source)},
        target_manager_paths={"MO2": str(tmp_path / "old-target")},
        _target_folder_resolution=None,
    )
    monkeypatch.setattr(transfer_gui_module.filedialog, "askdirectory", lambda **_kwargs: str(target))

    ProfileTransferDialog._browse_target(transfer)

    assert transfer.source_path_var.get() == str(source)
    assert transfer.target_path_var.get() == str(target.resolve())
    assert transfer.source_manager_paths["MO2"] == str(source)
    assert transfer.target_manager_paths["MO2"] == str(target.resolve())
