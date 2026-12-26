"""Every ticked option must reach the target, in Profile Transfer and in Collections."""
from __future__ import annotations

import contextlib
import json
import logging
from unittest.mock import patch

import pytest

from mo2_vortex_bridge import backup_manager, collection_transfer as ct, profile_data, transfer, transfer_gui
from mo2_vortex_bridge import vortex_database, vortex_direct
from mo2_vortex_bridge.collection_gui import CollectionTransferPanel, _wabbajack_export_selection
from mo2_vortex_bridge.profile_data import own_profile_features
from mo2_vortex_bridge.selection import DEFAULT_SELECTION
from mo2_vortex_bridge.vortex_leveldb import parse_flat_dict
from test_vortex_order_rule_storage import _MemoryDb

LOG = logging.getLogger("test-options")
GAME, DOMAIN = "skyrimse", "skyrimspecialedition"
OWN = ("local_loot_rules", "local_saves", "local_game_settings")
SELECTION = {**DEFAULT_SELECTION, "mod_files": True}


def _mo2(root, *, filled=True):
    for name in ("profiles/P", "mods", "downloads", "overwrite"):
        (root / name).mkdir(parents=True)
    (root / "ModOrganizer.ini").write_text("[General]\ngameName=Skyrim Special Edition\n", "utf-8")
    profile = root / "profiles" / "P"
    (profile / "modlist.txt").write_text("-Gamma\n+Beta\n+Alpha\n" if filled else "", "utf-8")
    (profile / "plugins.txt").write_text("*alpha.esp\n*beta.esp\n" if filled else "", "utf-8")
    (profile / "loadorder.txt").write_text("Skyrim.esm\nalpha.esp\nbeta.esp\n" if filled else "", "utf-8")
    # The profile has neither saves nor INIs of its own.
    (profile / "settings.ini").write_text("[General]\nLocalSaves=false\nLocalSettings=false\n", "utf-8")
    for index, name in enumerate(("Alpha", "Beta", "Gamma") if filled else ()):
        folder = root / "mods" / name
        folder.mkdir()
        (folder / "shared.txt").write_text(name, "utf-8")
        (folder / f"{name.lower()}.esp").write_bytes(b"TES4" + bytes(20))
        (folder / "meta.ini").write_text(
            f"[General]\nmodid={100 + index}\nversion=1.{index}.0\nrepository=Nexus\n"
            f"installationFile={name}-{100 + index}.zip\n[installedFiles]\nsize=1\n"
            f"1\\modid={100 + index}\n1\\fileid={1000 + index}\n", "utf-8")
    return root


class _Vortex:
    def __init__(self, root):
        self.root, self.user, self.staging = root, root / "user", root / "staging"
        for folder in (self.user / "state.v2", self.staging, root / "game"):
            folder.mkdir(parents=True)
        self.rows = {}
        self.put("settings###interface###profilesVisible", True)
        self.put(f"settings###gameMode###discovered###{GAME}###path", str(root / "game"))
        self.put("persistent###profiles###basis###gameId", GAME)
        self.put("persistent###profiles###basis###name", "Basis")

    def put(self, key, value):
        self.rows[key.encode()] = json.dumps(value).encode()

    def state(self):
        return parse_flat_dict({key.decode(): value.decode() for key, value in self.rows.items()})

    def db(self, *_args, **_kwargs):
        return _MemoryDb(self.rows)

    def profile(self, name="N"):
        profiles = self.state()["persistent"]["profiles"]
        key = next(key for key, value in profiles.items() if value.get("name") == name)
        return key, profiles[key]

    @contextlib.contextmanager
    def on(self):
        with contextlib.ExitStack() as stack:
            for owner, name, value in (
                (vortex_direct, "resolve_vortex_user_data_folder", self.user),
                (ct, "resolve_vortex_user_data_folder", self.user),
                (vortex_direct, "ensure_mod_managers_closed", None),
                (vortex_direct, "_resolve_vortex_game_id", GAME),
                (vortex_direct, "_resolve_staging_folder", self.staging),
                (vortex_direct, "_validate_staging_folder_outside_vortex_installation", self.staging),
                (vortex_direct, "discover_vortex_executable", self.root / "Vortex.exe"),
                (backup_manager, "default_backup_directory", self.root / "backup"),
                (profile_data, "_documents_candidates", [self.root / "Documents"]),
            ):
                stack.enter_context(patch.object(owner, name, return_value=value))
            yield


@pytest.fixture
def source(tmp_path):
    return _mo2(tmp_path / "source")


def _profile_transfer(tmp_path, source, **options):
    selection, vortex = {**SELECTION, **options}, _Vortex(tmp_path / "vortex")
    transfer_gui.export_mo2_bundle(
        source, "P", DOMAIN, tmp_path / "p.mvtb", LOG, source / "downloads", selection=selection,
        preserve_matching_identity=True)
    with vortex.on():
        vortex_database.migrate_mo2_profile_to_vortex_direct_db(
            tmp_path / "p.mvtb", source, vortex.user, "N", GAME, LOG, selection=selection, include_mod_files=True,
            db_factory=vortex.db, platform_name="nt", runner=lambda *_a, **_k: None)
    return vortex


def _package(tmp_path, source, **options):
    package = tmp_path / "c.json"
    ct.export_mo2_profile_as_collection_bundle(
        source, "P", DOMAIN, package, LOG, downloads_dir=source / "downloads", selection={**SELECTION, **options})
    ct.attach_collection_mod_files_archive(package, "mo2_profile", source, None, DOMAIN, LOG)
    return package


def _collection_import(tmp_path, package, **options):
    vortex = _Vortex(tmp_path / "vortex")
    with vortex.on():
        ct.import_bundle_to_vortex_profile(
            package, vortex.user, GAME, "N", LOG, include_mod_files=True, selection={**SELECTION, **options},
            db_factory=vortex.db, temporary_parent=tmp_path)
    return vortex


def _states(vortex, name="N"):
    return {key[:5].rstrip("-"): value["enabled"] for key, value in vortex.profile(name)[1]["modState"].items()}


@pytest.mark.parametrize("ticked", [True, False])
@pytest.mark.parametrize("route", ["profile_transfer", "collection"])
def test_ticked_profile_data_belongs_to_the_new_vortex_profile(tmp_path, source, route, ticked):
    options = dict.fromkeys(("plugin_order", "save_games", "game_settings"), ticked)
    if route == "profile_transfer":
        vortex = _profile_transfer(tmp_path, source, **options)
    else:
        vortex = _collection_import(tmp_path, _package(tmp_path, source), **options)
    features = vortex.profile()[1]["features"]
    assert {name: features.get(name, False) for name in OWN} == dict.fromkeys(OWN, ticked)


def test_unticked_profile_data_keeps_the_switches_of_an_existing_profile():
    off = dict.fromkeys(("plugin_order", "save_games", "game_settings"), False)
    existing = {"local_loot_rules": True, "local_saves": True, "local_game_settings": False}
    assert {**existing, **own_profile_features(GAME, off, {}, existing)} == existing
    # Vortex has these switches for Bethesda games only.
    assert not any(own_profile_features("witcher3", {}, {}).values())


@pytest.mark.parametrize("option", ["plugin_order", "profile_membership"])
def test_unticked_data_in_a_package_does_not_stop_the_import(tmp_path, source, option):
    package = _package(tmp_path, source)
    vortex = _collection_import(tmp_path, package, **{option: False})
    assert bool(vortex.profile()[1].get("modState")) is (option != "profile_membership")
    target = _mo2(tmp_path / "target", filled=False)
    transfer.import_bundle_to_mo2_profile(
        package, target, "N", LOG, include_mod_files=True, source_mods_root=source / "mods",
        selection={**SELECTION, option: False})
    assert (target / "profiles" / "N" / "modlist.txt").is_file()


@pytest.mark.parametrize("route", ["profile_transfer", "collection"])
def test_deactivated_mods_reach_vortex_as_deactivated(tmp_path, source, route):
    if route == "profile_transfer":
        vortex = _profile_transfer(tmp_path, source, transfer_deactivated_mods=True)
    else:
        package = _package(tmp_path, source, transfer_deactivated_mods=True)
        vortex = _collection_import(tmp_path, package, transfer_deactivated_mods=True)
    assert _states(vortex) == {"Alpha": True, "Beta": True, "Gamma": False}


def test_import_choice_for_deactivated_mods_beats_the_exported_one(tmp_path, source):
    package = _package(tmp_path, source, transfer_deactivated_mods=True)
    assert _states(_collection_import(tmp_path, package)) == {"Alpha": True, "Beta": True}


def test_collection_import_without_activation_status_keeps_the_mods(tmp_path, source):
    vortex = _collection_import(tmp_path, _package(tmp_path, source), mod_status=False)
    assert _states(vortex) == {"Alpha": False, "Beta": False}


@pytest.fixture
def vortex_package(tmp_path, source):
    (tmp_path / "from").mkdir()
    vortex = _profile_transfer(tmp_path / "from", source)
    key = next(key for key in vortex.state()["persistent"]["mods"][GAME] if key.startswith("Alpha"))
    vortex.put(f"persistent###mods###{GAME}###{key}###type", "dinput")
    package = tmp_path / "v.json"
    with vortex.on():
        result = ct.export_vortex_profile_as_collection_bundle(
            vortex.state(), GAME, vortex.profile()[0], package, LOG, SELECTION, source_root=vortex.user)
        packed = ct.attach_collection_mod_files_archive(
            package, "vortex_profile", vortex.user, vortex.state(), GAME, LOG,
            source_mod_keys=result["sourceModKeys"])
    assert packed["modsIncluded"] == 2
    assert "sourceInstallationPath" not in package.read_text("utf-8")
    return package


def test_vortex_package_with_mod_files_reaches_another_vortex(tmp_path, vortex_package):
    vortex = _collection_import(tmp_path, vortex_package)
    assert _states(vortex) == {"Alpha": True, "Beta": True}
    types = {key[:5].rstrip("-"): value.get("type") for key, value in vortex.state()["persistent"]["mods"][GAME].items()}
    assert types == {"Alpha": "dinput", "Beta": ""}
    assert sorted(path.read_text("utf-8") for path in vortex.staging.rglob("shared.txt")) == ["Alpha", "Beta"]


def test_vortex_package_with_mod_files_reaches_mo2(tmp_path, vortex_package):
    extracted = ct.extract_collection_mod_files_archive(
        vortex_package, ct.collection_mod_archive_for_bundle(vortex_package), tmp_path / "out", LOG)
    target = _mo2(tmp_path / "target", filled=False)
    transfer.import_bundle_to_mo2_profile(
        vortex_package, target, "N", LOG, include_mod_files=True, source_mods_root=extracted["modsRoot"],
        bundle_data=ct.bundle_with_mod_folders(vortex_package, extracted), selection=SELECTION)
    assert sorted(path.read_text("utf-8") for path in (target / "mods").rglob("shared.txt")) == ["Alpha", "Beta"]


def test_wabbajack_import_uses_the_chosen_options_for_its_own_package():
    assert _wabbajack_export_selection(["x", {"transfer_deactivated_mods": True, "reconstruct_fomod": False}]) == {
        **DEFAULT_SELECTION, "transfer_deactivated_mods": True, "reconstruct_fomod": False}
    assert _wabbajack_export_selection([]) == DEFAULT_SELECTION


class _Var:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class _Check:
    def configure(self, *, state):
        self.state = state


@pytest.mark.parametrize("target, state", [("mo2", "normal"), ("vortex_profile", "disabled")])
def test_requirement_separators_can_be_chosen_for_mo2_targets_only(target, state):
    panel = object.__new__(CollectionTransferPanel)
    names = ("requires_separators", "clean_all_separators")
    panel.import_target_var = _Var(target)
    panel.import_selection_vars = {name: _Var(name == "requires_separators") for name in names}
    panel.import_selection_checkboxes = {name: _Check() for name in names}
    panel._sync_import_separator_cleaner_option()
    assert panel.import_selection_checkboxes["requires_separators"].state == state
    assert panel.import_selection_vars["requires_separators"].get() is (target == "mo2")
