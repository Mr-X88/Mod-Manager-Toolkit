"""Vortex copies its plugin lists into the profile only at the next start."""
import json
import logging
import os
from datetime import datetime, timezone

import pytest

from mo2_vortex_bridge.plugin_activation import inactive_vortex_plugins
from mo2_vortex_bridge.profile_data import capture_vortex_profile_payload
from mo2_vortex_bridge.vortex_plugin_lists import current_plugin_folder

LOG = logging.getLogger("test.vortex-plugin-lists")
START = datetime(2026, 12, 31, 9, 0, tzinfo=timezone.utc).timestamp()


def _file(path, text, moment):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (moment, moment))


def _setup(tmp_path, *, written=60, synced="P", extra=()):
    """The profile copy is old; the shared list was written ``written`` seconds after the start."""
    user_data, shared = tmp_path / "Vortex", tmp_path / "Local" / "Skyrim Special Edition"
    profiles = user_data / "skyrimse" / "profiles"
    sync = {"profilePath": str(profiles / synced), "sourceFiles": [str(shared / "plugins.txt"), str(shared / "loadorder.txt")]}
    lines = [(-0.1, "first line"), (0, 'Vortex Version "2.12.0"'), (5, "sync to profile " + json.dumps(sync)),
             (7, "sync to profile complete "), (100, "last line"), *extra]
    log = "".join(datetime.fromtimestamp(START + at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{int(at * 1000) % 1000:03d}Z"
                  f" [INFO] [MAIN] {text}\n" for at, text in lines)
    _file(user_data / "vortex.log", log, START + 100)
    for name in ("plugins.txt", "loadorder.txt"):
        _file(profiles / "P" / name, "# old\n", START - 1000)
        _file(shared / name, "*One.esp\n" if name == "plugins.txt" else "One.esp\n", START + written)
    return user_data, profiles / "P", shared


def test_the_list_of_the_last_run_is_used_everywhere(tmp_path):
    user_data, profile, shared = _setup(tmp_path)
    assert current_plugin_folder(user_data, profile, LOG) == shared
    _file(user_data / "skyrimse" / "mods" / "a" / "One.esp", "", START)
    state = {"persistent": {"profiles": {"P": {"id": "P", "gameId": "skyrimse", "modState": {"a": {"enabled": True}}}},
                            "mods": {"skyrimse": {"a": {"id": "a", "state": "installed", "installationPath": "a"}}}}}
    assert inactive_vortex_plugins(state, user_data, "skyrimse", "P", LOG) is None
    _meta, files = capture_vortex_profile_payload(
        user_data, "skyrimse", "Skyrim Special Edition", "P", {},
        {"plugin_order": True, "save_games": False, "game_settings": False}, LOG, state=state)
    assert files["profile-data/plugin-order/plugins.txt"].startswith(b"*One.esp")
    assert (profile / "plugins.txt").read_text(encoding="utf-8") == "# old\n", "the source is only read"


@pytest.mark.parametrize("changes", [
    {"written": 5000}, {"written": -500}, {"synced": "Other"}, {"written": -2000},
    # Another instance ran later; this log only has its first lines.
    {"written": 5010, "extra": [(4999.9, "first line"), (5000, 'Vortex Version "2.12.0"')]}])
def test_a_list_of_another_profile_or_instance_is_not_used(tmp_path, changes):
    user_data, profile, _shared = _setup(tmp_path, **changes)
    assert current_plugin_folder(user_data, profile, LOG) == profile


def test_the_profile_is_used_without_a_log(tmp_path):
    user_data, profile, _shared = _setup(tmp_path)
    (user_data / "vortex.log").unlink()
    assert current_plugin_folder(user_data, profile, LOG) == profile
