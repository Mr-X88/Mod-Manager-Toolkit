# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Messages for the user are put together during a run and shown once at its end."""
import json
import logging
import queue
import re
from pathlib import Path

import pytest

from mo2_vortex_bridge.collection_gui import _CollectionQueueHandler
from mo2_vortex_bridge.localization import configure_localization
from mo2_vortex_bridge.logging_setup import (
    create_deferred_scan_logger, finish_run, mod_issue_group_extra, start_run,
)
from mo2_vortex_bridge.completion_window import (
    completion_segments, finished_with_issues, read_logged_issues, segments_text, show_completion_window,
)
from mo2_vortex_bridge.user_notifications import (
    INCOMPLETE, TEXTS, USER_NOTIFICATION, USER_NOTIFICATION_NAME, log_level_tag, user_note, user_notifications_notice,
)

LANGUAGES = Path(__file__).resolve().parents[1] / "languages"


def _run(tmp_path, *calls, status="success", **options):
    context = start_run(tmp_path, operation="profile-transfer", **options)
    for message, extra in calls:
        context.logger.info(message, extra=extra)
    finish_run(context, status)
    return context.run_dir, (context.run_dir / "summary.log").read_text(encoding="utf-8")


def test_equal_notes_are_put_together_and_keep_the_run_successful(tmp_path):
    run_dir, summary = _run(
        tmp_path,
        ("detail one", user_note("user_note_fomod_reinstall", ["Beta"])),
        ("detail two", user_note("user_note_fomod_reinstall", ["Alpha"])),
        ("detail three", user_note("user_note_fomod_reinstall", ["Beta"])),
        ("profile", user_note("user_note_select_profile", profile="Main")),
    )
    assert "Status: success" in summary and "Problems: none detected" in summary
    first, second = summary.split("User notifications:\n")[1].splitlines()[:2]
    assert first.startswith('  - Open Vortex, select the profile "Main"')  # the order of TEXTS
    assert second.endswith("Reinstall them in Vortex: Beta, Alpha")
    assert read_logged_issues(run_dir) == ([], []) and not finished_with_issues(run_dir)


@pytest.mark.parametrize("key", sorted(INCOMPLETE))
def test_missing_mods_are_not_a_plain_success(tmp_path, key):
    run_dir, summary = _run(tmp_path, ("detail", {**user_note(key, ["Alpha"]), **mod_issue_group_extra("Missing", ["Alpha"])}))
    assert "Status: completed_with_warnings" in summary and "Problems: none detected" in summary
    assert "USER NOTIFICATION — Missing" in (run_dir / "Mod Issues.log").read_text(encoding="utf-8")


def test_a_failed_run_does_not_tell_what_to_do_with_its_result(tmp_path):
    _run_dir, summary = _run(
        tmp_path, ("a", user_note("user_note_select_profile", profile="Main")),
        ("b", user_note("user_note_download_first", ["Alpha"])), status="failed")
    assert "select the profile" not in summary and "run the transfer again: Alpha" in summary


@pytest.mark.parametrize("status", ["completed", "cancelled"])
def test_missing_archive_of_an_installed_mod_is_no_topic_after_a_cancellation(tmp_path, status):
    detail = ("detail", user_note("user_note_archive_file_missing", ["Alpha"], manager="MO2"))
    _run_dir, summary = _run(tmp_path, detail, status=status)
    assert ("MO2 knows the archives of these mods" in summary) == (status == "completed")
    assert "WARNING" not in summary


def test_mods_of_the_archive_installation_are_not_reported_twice(tmp_path):
    _run_dir, summary = _run(
        tmp_path, ("plan", user_note("user_note_not_transferred", ["Installed later", "Unknown"])),
        ("plan", user_note("user_note_archive_file_missing", ["Installed later"])),
        ("archives", {"mvtb_archive_jobs": ["Installed later"]}))
    assert "matched or installed: Unknown\n" in summary and "Installed later" not in summary


def test_completion_window_uses_the_language_and_shortens_long_lists(tmp_path):
    configure_localization({code: json.loads((LANGUAGES / f"{code}.json").read_text(encoding="utf-8"))
                            for code in ("en", "de")}, "de")
    try:
        run_dir, _summary = _run(
            tmp_path, ("plugins", user_note("user_note_plugins_inactive", [f"{n}.esp" for n in range(12)], count=12, total=40)))
        notice = user_notifications_notice(run_dir, "Für dich:")
    finally:
        configure_localization({}, "en")
    assert notice.startswith("Für dich:\n- 12 von 40 Plugins sind im Quellprofil nicht aktiv.")
    assert notice.endswith("7.esp, … (+4)")


def _window(run_dir, **options):
    """Return the window text; the complete summary.log is always at its end."""
    text = segments_text(completion_segments(lambda key: key, run_dir, "Headline", ["Fact"], **options))
    summary = (run_dir / "summary.log").read_text(encoding="utf-8").strip()
    assert "Status: " in summary and text.endswith(f"\n\nsummary.log\n{summary}")
    return text.removesuffix(f"\n\nsummary.log\n{summary}")


def test_completion_window_without_a_summary_log(tmp_path):
    for log_dir in (None, tmp_path):
        assert segments_text(completion_segments(lambda key: key, log_dir, "Headline", ["Fact"])) == "Headline\nFact"


def test_completion_window_shows_what_summary_log_has(tmp_path):
    context = start_run(tmp_path, operation="profile-transfer")
    context.logger.info("note", extra=user_note("user_note_select_profile", profile="Main"))
    context.logger.warning("Transfer warning: Reparse points skipped: 1")
    context.logger.warning("Lookup failed")
    try:
        raise OSError("disk")
    except OSError:
        context.logger.exception("Copy failed: disk")
    finish_run(context, "success")
    assert finished_with_issues(context.run_dir)
    assert _window(context.run_dir, warnings=["Reparse points skipped: 1"], errors=["disk"], mods=["Alpha: missing"]) == (
        "Headline\nFact\n\n"
        "import_notice_error_label (1)\n- Copy failed: disk\n\n"
        'user_notification_notice\n- Open Vortex, select the profile "Main" and choose "Deploy Mods". '
        "The mods are not active in the game before that.\n\n"
        "import_notice_warning_label (2)\n- Reparse points skipped: 1\n- Lookup failed\n\n"
        "transfer_warning_mods_group (1)\n- Alpha: missing")


def test_completion_window_has_no_empty_sections_and_no_private_paths(tmp_path):
    run_dir, _summary = _run(tmp_path, ("Normal progress", None))
    assert _window(run_dir) == "Headline\nFact"
    assert "Someone" not in _window(run_dir, errors=[r"Cannot open C:\\Users\\Someone\\file.txt"])


def test_an_incomplete_result_is_no_plain_success_in_the_window(tmp_path):
    run_dir, _summary = _run(tmp_path, ("detail", user_note("user_note_not_transferred", ["Alpha"])))
    assert read_logged_issues(run_dir) == ([], []) and finished_with_issues(run_dir)


@pytest.mark.parametrize("with_note", [True, False])
def test_completion_window_is_one_text_field_and_closes(tmp_path, with_note):
    import tkinter as tk
    from tkinter import ttk
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("no display")
    seen = {}

    def look():
        dialog = next(child for child in root.winfo_children() if isinstance(child, tk.Toplevel))

        def every(widget):
            return [widget, *(item for child in widget.winfo_children() for item in every(child))]
        fields = [item for item in every(dialog) if isinstance(item, tk.Text)]
        buttons = [item for item in every(dialog) if isinstance(item, ttk.Button)]
        hints = [item for item in every(dialog) if isinstance(item, ttk.Label)
                 and item["text"] == "user_notification_no_bug"]
        seen["below"] = [item.winfo_rooty() >= max(b.winfo_rooty() + b.winfo_height() for b in buttons) for item in hints]
        seen.update(text=fields[0].get("1.0", "end-1c"), fields=len(fields), state=str(fields[0]["state"]),
                    bottom=max(item.winfo_rooty() + item.winfo_height() for item in buttons),
                    window=dialog.winfo_rooty() + dialog.winfo_height())
        next(item for item in buttons if item["text"] == "transfer_warning_close").invoke()
    try:
        segments = completion_segments(lambda key: key, None, "Done", ["Fact"], warnings=["Long warning " * 20] * 1,
                                       mods=[f"Mod {number}: missing" for number in range(200)])
        if with_note:
            segments.append(("- Note", "USER NOTIFICATION"))
        root.after(300, look)
        show_completion_window(root, lambda key: key, "Title", segments, tmp_path)
    finally:
        root.destroy()
    assert (seen["fields"], seen["state"]) == (1, "disabled")
    assert seen["text"] == segments_text(segments)
    assert seen["below"] == ([True] if with_note else []), "the hint is the last line, only with notifications"
    assert seen["bottom"] <= seen["window"], "the buttons stay visible with long lists"


def test_no_note_gives_no_section(tmp_path):
    run_dir, summary = _run(tmp_path, ("Normal progress", None))
    assert "User notifications" not in summary and user_notifications_notice(run_dir, "For you:") == ""


def test_a_note_of_a_scan_is_shown_by_the_next_run(tmp_path):
    logger, collector = create_deferred_scan_logger("collection-scan")
    logger.info("old file", extra=user_note("user_note_old_state"))
    _run_dir, summary = _run(tmp_path, deferred_scan_logs=collector.entries)
    assert "MMT read an older saved state" in summary


def test_log_window_shows_the_notes_at_the_end_with_their_own_colour(tmp_path):
    target = queue.Queue()
    context = start_run(tmp_path, operation="profile-transfer")
    context.logger.addHandler(_CollectionQueueHandler(target))
    context.logger.info("detail", extra=user_note("user_note_start_vortex"))
    context.logger.info("last step")
    finish_run(context, "success")
    events = [target.get_nowait() for _ in range(target.qsize())]
    assert [level for _kind, _line, level in events] == [logging.INFO, logging.INFO, USER_NOTIFICATION, logging.INFO]
    assert "USER NOTIFICATION  The profile is saved" in events[2][1]
    assert [log_level_tag(value) for value in (None, logging.INFO, USER_NOTIFICATION, logging.WARNING, logging.CRITICAL)] == [
        None, None, USER_NOTIFICATION_NAME, "WARNING", "ERROR"]


@pytest.mark.parametrize("path", sorted(LANGUAGES.glob("*.json")), ids=lambda path: path.stem)
def test_every_language_has_all_notes(path):
    texts = json.loads(path.read_text(encoding="utf-8"))["translations"]
    for key, english in TEXTS.items():
        assert sorted(re.findall(r"{\w+}", texts[key])) == sorted(re.findall(r"{\w+}", english)), key
        assert (texts[key] == english) == (path.stem == "en"), key


def test_an_unknown_note_is_refused():
    with pytest.raises(KeyError):
        user_note("user_note_typo")
