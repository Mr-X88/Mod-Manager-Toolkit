"""Vortex expects a marker file in its staging folder."""
import logging

import pytest

from mo2_vortex_bridge.vortex_staging_marker import (
    STAGING_MARKER, mark_staging_folder, remove_new_empty_staging_folder,
)

LOG = logging.getLogger("test.vortex-staging-marker")
STATE = {"app": {"instanceId": "abc-1"}}
MODS = {"a": {"id": "a", "state": "installed", "installationPath": "a"}, "b": {"id": "b", "state": "downloaded"}}


def test_a_new_staging_folder_is_marked_like_vortex_does_it(tmp_path):
    (tmp_path / "a").mkdir()
    assert mark_staging_folder(STATE, MODS, tmp_path, "skyrimse", LOG)
    assert (tmp_path / STAGING_MARKER).read_bytes() == b'{"instance":"abc-1","game":"skyrimse"}'


def test_the_marker_of_another_instance_is_kept(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / STAGING_MARKER).write_text("other", encoding="utf-8")
    assert not mark_staging_folder(STATE, MODS, tmp_path, "skyrimse", LOG)
    assert (tmp_path / STAGING_MARKER).read_text(encoding="utf-8") == "other"


@pytest.mark.parametrize("state, folder", [(STATE, None), ({}, "a")])
def test_a_folder_without_its_mods_or_an_unknown_instance_is_not_marked(tmp_path, state, folder):
    if folder:
        (tmp_path / folder).mkdir()
    assert not mark_staging_folder(state, MODS, tmp_path, "skyrimse", LOG)
    assert not (tmp_path / STAGING_MARKER).exists()


@pytest.mark.parametrize("existed, content, kept", [(False, False, False), (True, False, True), (False, True, True)])
def test_only_a_new_and_empty_folder_is_removed(tmp_path, existed, content, kept):
    staging = tmp_path / "mods"
    staging.mkdir()
    if content:
        (staging / "a").mkdir()
    remove_new_empty_staging_folder(staging, existed, LOG)
    assert staging.exists() is kept
