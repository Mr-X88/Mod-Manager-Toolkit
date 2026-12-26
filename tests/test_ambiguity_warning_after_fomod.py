# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Several matching mods are reported only when the FOMOD choice cannot decide between them."""
from __future__ import annotations

import logging
from pathlib import Path

import pytest
from test_fomod_equal_variants import FIRST, SECOND, _to_vortex
from test_fomod_install_check import _choice, _transfer

from mo2_vortex_bridge.mod_matching import ModMatchingContext


def _messages(caplog, level: int) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == level]


@pytest.mark.parametrize("first, target", [("BHUNP", SECOND), ("3BA", FIRST)])
def test_no_warning_when_the_fomod_choice_decides(tmp_path: Path, caplog, first: str, target: str):
    caplog.set_level(logging.INFO)
    _report, _folders, new_mods = _to_vortex(tmp_path, {FIRST: _choice(first), SECOND: _choice("3BA")}, FIRST)
    assert list(new_mods) == [target]
    assert not [text for text in _messages(caplog, logging.WARNING) if "AMBIGUOUS" in text]
    decided = [text for text in _messages(caplog, logging.INFO) if text.startswith("FOMOD choice decided")]
    assert len(decided) == 1 and f"target={target} " in decided[0]


def test_no_warning_when_no_variant_has_the_choice(tmp_path: Path, caplog):
    caplog.set_level(logging.INFO)
    _to_vortex(tmp_path, {FIRST: _choice("BHUNP"), SECOND: _choice("BHUNP")}, FIRST)
    assert not [text for text in _messages(caplog, logging.WARNING) if "AMBIGUOUS" in text]
    assert any("none has this FOMOD choice" in text for text in _messages(caplog, logging.INFO))


@pytest.mark.parametrize("second, options", [
    (_choice("3BA"), {"fomod_version_matching": False}),  # comparison switched off
    (None, {}),  # neither variant has a saved choice
])
def test_warning_stays_when_the_match_is_really_ambiguous(tmp_path: Path, caplog, second, options):
    first = _choice("3BA") if options else None
    report, _folders, new_mods = _to_vortex(tmp_path, {FIRST: first, SECOND: second}, FIRST, **options)
    assert not new_mods and report["modsSkippedAmbiguousMatching"] == 1
    warnings = [record for record in caplog.records if "Mod Matching AMBIGUOUS" in record.getMessage()]
    assert len(warnings) == 1 and warnings[0].levelno == logging.WARNING
    assert FIRST in warnings[0].getMessage() and SECOND in warnings[0].getMessage()


def test_other_callers_still_get_the_warning_at_once(caplog):
    context = ModMatchingContext([["name"]], logger=logging.getLogger("test.ambiguity"))
    for key in ("one", "two"):
        context.add_target(key, {"name": "Mod"}, name_aliases=["Mod"], archive_file_metadata={})
    assert context.find_candidates_across_rows({"name": "Mod"}) == []
    assert sum("AMBIGUOUS" in text for text in _messages(caplog, logging.WARNING)) == 1
    context.settle_ambiguity(False)  # nothing was deferred
    assert sum("AMBIGUOUS" in text for text in _messages(caplog, logging.WARNING)) == 1


def test_vortex_to_mo2_summary_has_no_false_warning(tmp_path: Path, monkeypatch):
    import shutil

    def add_second(target: Path) -> None:
        shutil.copytree(target / "mods" / "correct", target / "mods" / "correct (second)")

    _choices, summary = _transfer(tmp_path, monkeypatch, prepare=add_second, expected=("+wrong",), mod_files=True)
    assert "AMBIGUOUS" not in summary
    logs = next((tmp_path / "logs").rglob("FOMOD.log")).read_text(encoding="utf-8")
    assert "FOMOD choice decided between several matching mods: source='correct'" in logs
    assert not list((tmp_path / "logs").rglob("Mod Issues.log")) or "Ambiguous mod matching" not in next(
        (tmp_path / "logs").rglob("Mod Issues.log")).read_text(encoding="utf-8")
