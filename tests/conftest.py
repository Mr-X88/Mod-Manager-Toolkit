# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import copy
import json
import socket
import subprocess
import time
from functools import lru_cache
from pathlib import Path

import pytest


@lru_cache(maxsize=1)
def _cached_test_language_catalogs():
    root = Path(__file__).resolve().parents[1] / "languages"
    result = {}
    for path in root.glob("*.json"):
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        result[path.stem.casefold()] = {
            "name": str(data.get("language_name") or path.stem),
            "translations": dict(data.get("translations") or {}),
        }
    return result


@pytest.fixture(autouse=True, scope="session")
def _never_start_the_installed_vortex():
    """A test with a wrong setup must not open the real Vortex of this computer."""
    original = subprocess.Popen.__init__

    def guarded(self, args, *rest, **options):
        program = args if isinstance(args, (str, Path)) else args[0]
        if "vortex.exe" in str(program).casefold():
            raise AssertionError(f"A test tried to start the installed Vortex: {args}")
        original(self, args, *rest, **options)

    subprocess.Popen.__init__ = guarded
    yield
    subprocess.Popen.__init__ = original


@pytest.fixture(autouse=True, scope="session")
def _no_internet():
    """The result of a test must not depend on a website."""
    original = socket.getaddrinfo

    def local_only(host, *args, **options):
        if host not in (None, "", "localhost", "127.0.0.1", "::1"):
            raise OSError("no network in tests")
        return original(host, *args, **options)

    socket.getaddrinfo = local_only
    yield
    socket.getaddrinfo = original


@pytest.fixture(autouse=True, scope="session")
def _start_tk_again_after_a_random_failure():
    """Tcl sometimes does not start on Windows. The tests of a window would then be skipped without need."""
    import tkinter
    original = tkinter.Tk.__init__

    def patient(self, *args, **options):
        for _attempt in range(4):
            try:
                return original(self, *args, **options)
            except tkinter.TclError:
                time.sleep(0.2)
        return original(self, *args, **options)

    tkinter.Tk.__init__ = patient
    yield
    tkinter.Tk.__init__ = original


@pytest.fixture(autouse=True)
def _no_nexus_archive_contents(monkeypatch):
    """The check of a Wabbajack list must not ask Nexus Mods during a test."""
    from mo2_vortex_bridge import nexus_file_contents

    def offline(*_args, **_kwargs):
        raise OSError("no network in tests")
    monkeypatch.setattr(nexus_file_contents, "_post_graphql", offline)
    nexus_file_contents._cache.clear()
    nexus_file_contents._game_ids.clear()


@pytest.fixture(autouse=True)
def _own_mmtools_list(monkeypatch, tmp_path_factory):
    """A test must not create or read the user's own MMTools list."""
    from mo2_vortex_bridge import mod_tools

    folder = tmp_path_factory.mktemp("mmtools")
    monkeypatch.setattr(mod_tools, "user_root_mod_list_root", lambda: folder)
    return folder


@pytest.fixture(autouse=True)
def _stable_german_worker_messages(request):
    """Keep German-message assertions independent of test execution order."""
    module_name = request.module.__name__.rsplit(".", 1)[-1]
    localized_modules = {
        "test_skyrim_patch_sources",
        "test_skyrim_version_manager",
        "test_skyrim_version_manager_gui",
        "test_vortex_cli_download_pages",
    }
    if module_name not in localized_modules:
        yield
        return

    from mo2_vortex_bridge import localization

    previous_catalogs = copy.deepcopy(localization._CATALOGS)
    previous_language = localization._LANGUAGE
    localization.configure_localization(_cached_test_language_catalogs(), "de")
    try:
        yield
    finally:
        restore = {code: {"translations": values} for code, values in previous_catalogs.items()}
        localization.configure_localization(restore, previous_language)
