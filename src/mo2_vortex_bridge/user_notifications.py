"""Messages for the user after a run: what to do next, what is missing, what to know.

The place that notices something logs its technical details as usual and adds
``extra=user_note(...)``. Equal messages are put together during the run and
are shown once at its end: in the log window, in summary.log (English) and in
the completion window (language of the program).
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Iterable

from .localization import translate_key
from .privacy import redact_sensitive_text

# Between INFO and WARNING: a run with only these messages still counts as successful.
USER_NOTIFICATION = 25
USER_NOTIFICATION_NAME = "USER NOTIFICATION"
logging.addLevelName(USER_NOTIFICATION, USER_NOTIFICATION_NAME)

# The English texts are the same as in languages/en.json. They are shown in this order.
TEXTS = {
    # What the user has to do.
    "user_note_rollback_incomplete": "The stopped run could not be undone completely. Close the mod manager and every program that uses its folder. Then restore this backup in MMT: {backup}",
    "user_note_select_profile": 'Open Vortex, select the profile "{profile}" and choose "Deploy Mods". The mods are not active in the game before that.',
    "user_note_check_plugins": 'Another Vortex instance or program used the same plugin list last. Vortex may therefore replace the plugins of the profile "{profile}" at its next start. Check in Vortex under "Plugins" whether they are all enabled.',
    "vortex_collection_download_notice": 'Vortex can download {count} missing mods itself. Open Vortex > Collections, select this Collection and choose "Resume". You must be logged in to Nexus Mods; without Premium you confirm every download.',
    "user_note_download_first": "These mods were not installed because their archives are missing. Download the archives and run the transfer again:",
    "user_note_fomod_reinstall": "The installed files of these mods do not match their saved FOMOD choice. Reinstall them in Vortex:",
    "user_note_root_reinstall": "These mods belong in the game folder, and their existing files were kept unchanged. Reinstall them in Vortex if they do not work:",
    "user_note_start_vortex": "The profile is saved, but Vortex could not be started. Please start Vortex yourself.",
    "user_note_tools_after_deploy": 'These tools work only after "Deploy Mods" in Vortex:',
    # What is missing in the result.
    "user_note_archive_failed": 'These mods could not be installed from their archives. The reason for each mod is in "Mod Issues.log":',
    "user_note_not_transferred": "These mods are missing or incomplete in the destination profile because they could not be matched or installed:",
    "user_note_collection_data_missing": "MMT and Vortex cannot assign these mods to the Collection because the necessary data is missing. There are no installed mod files, no archive file and no download information (website or Nexus file ID). Install these mods yourself and import the Collection again:",
    "user_note_folder_missing": "These mods are in the profile, but their mod folder is missing:",
    "user_note_fomod_unknown": "The original FOMOD choice of these mods is unknown, and the files needed to work it out are missing:",
    "user_note_archive_file_missing": "{manager} knows the archives of these mods, but the files are missing. You only need to download them again if you want to reinstall these mods:",
    # What is good to know.
    "user_note_plugins_inactive": "{count} of {total} plugins are not active in the source profile. They are transferred as inactive:",
    "user_note_plugins_inactive_collection": "{count} of {total} plugins are not active in the source profile:",
    "user_note_plugin_list_missing": "The source profile has no list of active plugins (plugins.txt). Please check in the destination which plugins are active.",
    "user_note_rules_global": "The order rules (before/after) apply to all Vortex profiles, not only to this one.",
    "user_note_old_state": "The current Vortex database could not be used. MMT read an older saved state, so the latest changes in Vortex may be missing.",
    "fomod_no_effect_notice": "FOMOD options without effect were found and not activated. The installed files are the same with and without them:",
    "mm_tools_notice": "Tools added or corrected:",
    "user_note_old_folder": "The old folder of the replaced Collection could not be deleted. You can delete it yourself in the staging folder of Vortex:",
}
# The result is incomplete, so the run is not a plain success.
INCOMPLETE = {
    "user_note_download_first", "user_note_archive_failed", "user_note_not_transferred", "user_note_folder_missing",
    "user_note_collection_data_missing",
    "user_note_fomod_unknown", "user_note_archive_file_missing",
}
# These describe a finished transfer and would be wrong after an error or a cancellation.
_ONLY_AFTER_SUCCESS = {
    "user_note_select_profile", "user_note_check_plugins", "vortex_collection_download_notice",
    "user_note_collection_data_missing",
    "user_note_root_reinstall", "user_note_start_vortex", "user_note_tools_after_deploy", "user_note_rules_global",
    "user_note_archive_file_missing",
    "mm_tools_notice", "user_note_old_folder",
}
_ONE_ITEM_PER_LINE = {"fomod_no_effect_notice", "mm_tools_notice"}
_SHOWN_ITEMS = 8  # in the completion window; summary.log has all of them

# Notes of the runs of this session: run folder -> [(key, values, items)]
_finished: dict[str, list[tuple[str, dict[str, Any], list[str]]]] = {}


def user_note(key: str, items: Iterable[Any] = (), **values: Any) -> dict[str, Any]:
    """Return the ``extra`` of a log call that also tells the user something after the run."""
    if key not in TEXTS:
        raise KeyError(key)
    return {"mvtb_user_note": (key, values, [str(item).strip() for item in items if str(item or "").strip()])}


def log_level_tag(level: int | None) -> str | None:
    """Return the colour tag of a log line in the program window."""
    if not level or level < USER_NOTIFICATION:
        return None
    if level >= logging.ERROR:
        return "ERROR"
    return "WARNING" if level >= logging.WARNING else USER_NOTIFICATION_NAME


class UserNoteCollector(logging.Handler):
    """Put the notes of one run together."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self._notes: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}
        self._archive_jobs: set[str] = set()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._archive_jobs.update(str(name).casefold() for name in getattr(record, "mvtb_archive_jobs", ()))
            note = getattr(record, "mvtb_user_note", None)
            if note:
                key, values, items = note
                known_values, known_items = self._notes.setdefault(key, ({}, {}))
                known_values.update({name: redact_sensitive_text(str(value)) for name, value in values.items()})
                for item in items:
                    item = redact_sensitive_text(item)
                    known_items.setdefault(item.casefold(), item)
        except Exception:
            # Collecting must never break the operation being logged.
            return

    def notes(self, successful: bool) -> list[tuple[str, dict[str, Any], list[str]]]:
        """Return (key, values, items) in the order of ``TEXTS``."""
        result = []
        for key in TEXTS:
            if key not in self._notes or not successful and key in _ONLY_AFTER_SUCCESS:
                continue
            values, items = self._notes[key]
            if key in {"user_note_not_transferred", "user_note_archive_file_missing", "user_note_collection_data_missing"}:
                # The archive installation has installed these mods or reports them itself.
                left = [item for name, item in items.items() if name not in self._archive_jobs]
                if items and not left:
                    continue
                result.append((key, values, left))
            else:
                result.append((key, values, list(items.values())))
        return result


def _text(template: str, values: dict[str, Any]) -> str:
    try:
        return template.format(**values)
    except (KeyError, ValueError, IndexError):
        return template


def note_lines(note: tuple[str, dict[str, Any], list[str]]) -> list[str]:
    """Return one note with all its items in English for the logs."""
    key, values, items = note
    text = _text(TEXTS[key], values)
    if key in _ONE_ITEM_PER_LINE:
        return [text, *(f"  - {item}" for item in items)]
    return [" ".join(filter(None, (text, ", ".join(items))))]


def remember_notes(run_dir: str | Path, notes: list[tuple[str, dict[str, Any], list[str]]]) -> None:
    """Keep the notes of a finished run for its completion window."""
    _finished[str(Path(run_dir))] = notes


def user_notifications_notice(log_dir: str | Path, heading: str) -> str:
    """Return the notes of a finished run in the language of the program."""
    parts = []
    for key, values, items in _finished.get(str(Path(log_dir)), []):
        text = "- " + _text(translate_key(key) or TEXTS[key], values)
        shown, more = items[:_SHOWN_ITEMS], len(items) - _SHOWN_ITEMS
        if more > 0:
            shown.append(f"… (+{more})")
        if key in _ONE_ITEM_PER_LINE:
            text += "".join(f"\n    {item}" for item in shown)
        elif shown:
            text += "\n    " + ", ".join(shown)
        parts.append(text)
    return "\n".join([heading, *parts]) if parts else ""
