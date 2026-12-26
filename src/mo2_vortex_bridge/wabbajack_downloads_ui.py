"""Window with the checked mods of a Wabbajack list and the missing files.

It looks like the list of the Archive file Installer: one tab per category,
blue rows open their page with a double click.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import os
import tkinter as tk
import webbrowser
from collections import Counter
from tkinter import filedialog, ttk
from typing import Any, Callable

from .wabbajack_downloads import is_web_link
from .wabbajack_plan import (
    FOMOD_BOTH, FOMOD_DIFFERENT, FOMOD_LIST, FOMOD_MISSING, FOMOD_NONE, FOMOD_PLUS, FOMOD_STATES, FOMOD_UNCHECKED,
    WAY_FILES, WAY_NONE, WAY_SKIP, WAY_VARIANT,
    ModPlan, WabbajackPlan,
)

_TABS = (
    ("download", "archive_preflight_category_download"),
    ("local", "archive_preflight_category_local"),
    ("installed", "archive_preflight_category_installed"),
)
_COLUMNS = (
    ("#0", "archive_preflight_mod", 250), ("archive", "archive_preflight_archive", 230),
    ("size", "wj_manual_column_size", 80), ("fomod", "", 215),
    ("way", "wj_plan_column_way", 180), ("state", "wj_manual_column_state", 100),
)

_FOMOD_NAMES = {FOMOD_PLUS: "FOMOD Plus", FOMOD_LIST: "Wabbajack FOMOD"}  # the same in every language
_FOMOD_TEXT = {
    FOMOD_NONE: "wj_plan_fomod_none", FOMOD_BOTH: "wj_plan_fomod_both", FOMOD_DIFFERENT: "wj_plan_fomod_different",
    FOMOD_MISSING: "wj_plan_fomod_missing", FOMOD_UNCHECKED: "wj_plan_fomod_unknown",
}
_WAY_TEXT = {
    WAY_FILES: "wj_plan_way_files", WAY_VARIANT: "wj_plan_way_variant",
    WAY_SKIP: "wj_plan_way_skip", WAY_NONE: "wj_plan_way_none",
}


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def mod_explanation(plan: WabbajackPlan, mod: ModPlan) -> str:
    """Return the language key of the sentence that explains this mod."""
    if plan.way(mod) == WAY_SKIP:
        return "wj_plan_text_skip" if mod.same_choice or mod.identical else "wj_plan_text_skip_differs"
    if mod.unproven and mod.fomod != FOMOD_UNCHECKED and plan.way(mod) == WAY_VARIANT:
        return "wj_plan_text_variant_files"
    if mod.fomod == FOMOD_MISSING:
        return "wj_plan_text_missing"
    if mod.changed:
        return "wj_plan_text_changed"
    if mod.fomod == FOMOD_UNCHECKED:
        return "wj_plan_text_unknown"
    if mod.fomod == FOMOD_NONE:
        return "wj_plan_text_none"
    return "wj_plan_text_variant" if mod.target else "wj_plan_text_complete"


def fomod_state_text(state: str, translate: Callable[..., str]) -> str:
    return _FOMOD_NAMES.get(state) or translate(_FOMOD_TEXT[state])


def shown_fomod_states(counts: list[dict[str, int]]) -> list[str]:
    """Return the states to show; "checked after download" only if it occurs."""
    return [state for state in FOMOD_STATES
            if state != FOMOD_UNCHECKED or any(item.get(state) for item in counts)]


def recovery_note(mod: ModPlan) -> str:
    """Return the key of the sentence about choices that MMT works out itself."""
    if mod.recovered:
        return "wj_plan_text_recovered"
    if mod.confirmed:
        return "wj_plan_text_confirmed"
    if mod.fomod == FOMOD_MISSING and not mod.supplied and any(not item.get("path") for item in mod.archives):
        return "wj_plan_text_recover_later"
    return ""


class WabbajackPlanDialog:
    """Shows the checked list.

    ``action`` is "recheck", "continue" or empty after a cancellation.
    ``downloads`` names buttons for programs that can download the files.
    """

    def __init__(self, parent: tk.Misc, plan: WabbajackPlan, translate: Callable[..., str],
                 folders: list[str], downloads: dict[str, Callable[[tk.Toplevel], Any]] | None = None) -> None:
        self.plan = plan
        self.folders = folders
        self.action = ""
        self.downloads = downloads or {}
        self._t = translate
        dialog = self.window = tk.Toplevel(parent)
        dialog.title(translate("wj_plan_title"))
        dialog.transient(parent.winfo_toplevel())
        dialog.geometry("1080x640")
        dialog.minsize(820, 460)

        links = {item["hash"]: item["link"] for item in plan.missing}
        # One row per file that is missing, otherwise one row per mod.
        self.rows: dict[str, list[tuple[ModPlan, dict[str, Any]]]] = {"download": [], "local": [], "installed": []}
        shown: set[str] = set()
        for mod in plan.mods:
            if plan.way(mod) == WAY_SKIP and not any(item["hash"] in links for item in mod.archives):
                self.rows["installed"].append((mod, mod.archives[0] if mod.archives else {}))
                continue
            absent = [item for item in mod.archives if not item.get("path")]
            for item in absent:
                if item["hash"] not in shown:  # several mods can use one file
                    shown.add(item["hash"])
                    self.rows["download"].append((mod, {**item, "link": links.get(item["hash"], item["link"])}))
            if not absent:
                self.rows["local"].append((mod, mod.archives[0] if mod.archives else {}))
        self._build(dialog)

    def _build(self, dialog: tk.Toplevel) -> None:
        plan, t = self.plan, self._t
        header = ttk.Frame(dialog, padding=(14, 12, 14, 4))
        header.pack(fill="x")
        ttk.Label(header, text=t("wj_plan_summary", profile=plan.profile or "-"), wraplength=1030,
                  justify="left").pack(anchor="w")
        bold = ("TkDefaultFont", 9, "bold")
        ttk.Label(header, font=bold, text="    ".join(
            f"{t(key)}: {len(self.rows[name])}" for name, key in _TABS)).pack(anchor="w", pady=(8, 0))
        counts = Counter(mod.fomod_state for mod in plan.mods)
        ttk.Label(header, font=bold, wraplength=1030, justify="left", text="    ".join(
            f"{fomod_state_text(state, t)}: {counts[state]}" for state in shown_fomod_states([counts])
        )).pack(anchor="w", pady=(2, 2))
        if plan.missing:
            total = sum(int(item["size"]) for item in plan.missing)
            ttk.Label(
                header, wraplength=1030, justify="left", foreground="#9a5b00",
                text=t("wj_manual_note", count=len(plan.missing), size=format_size(total)),
            ).pack(anchor="w", pady=(4, 0))
        if plan.reused:
            ttk.Label(header, text=t("wj_manual_reused", count=plan.reused)).pack(anchor="w", pady=(4, 0))
        if plan.game_folder:
            from .wabbajack_game_files import version_differs

            manager = "MO2" if plan.request and plan.request[1] == "mo2" else "Vortex"
            ttk.Label(header, wraplength=1030, justify="left", text=t(
                "wj_game_folder", manager=manager, folder=plan.game_folder, version=plan.game_version or "?",
            )).pack(anchor="w", pady=(4, 0))
            warnings = []
            if version_differs(plan.game_version, plan.list_game_version):
                warnings.append(t("wj_game_version_differs", version=plan.list_game_version))
            if plan.game_files_absent:
                names = ", ".join(plan.game_files_absent[:8]) + (" …" if len(plan.game_files_absent) > 8 else "")
                warnings.append(t("wj_game_files_absent", count=len(plan.game_files_absent), files=names))
            if warnings:
                ttk.Label(header, wraplength=1030, justify="left", foreground="#9a5b00",
                          text=" ".join(warnings)).pack(anchor="w", pady=(2, 0))

        footer = ttk.Frame(dialog, padding=(14, 2, 14, 12))
        footer.pack(side="bottom", fill="x")
        remaining = ttk.Frame(dialog, padding=(14, 4, 14, 0))
        remaining.pack(side="bottom", fill="x")
        for key, command in self.downloads.items():
            ttk.Button(remaining, text=t(key), command=lambda run=command: run(dialog)).pack(side="left", padx=(0, 8))
        self.remaining = ttk.Label(
            remaining, font=bold, foreground="#9a5b00" if plan.missing else "#2e7d32",
            text=t("wj_manual_remaining", count=len(plan.missing),
                   size=format_size(sum(int(item["size"]) for item in plan.missing)))
            if plan.missing else t("wj_external_ready" if plan.installed else "wj_manual_complete"))
        self.remaining.pack(side="right")
        for key, command, side in (
            ("wj_manual_open_page", self.open_selected, "left"),
            ("wj_manual_open_folder", self.open_folder, "left"),
            ("wj_manual_add_folder", self.add_folder, "left"),
            ("archive_preflight_cancel", dialog.destroy, "right"),
            ("wj_manual_continue", self.accept, "right"),
            ("wj_manual_recheck", self.recheck, "right"),
        ):
            button = ttk.Button(footer, text=t(key), command=command)
            button.pack(side=side, padx=(0, 8) if side == "left" else (8, 0))
            if key == "wj_manual_continue":
                self.continue_button = button
                button.configure(state="disabled" if plan.missing else "normal")
        self.folder_text = tk.StringVar(master=dialog)
        ttk.Label(dialog, textvariable=self.folder_text, wraplength=1030, justify="left",
                  foreground="#666666").pack(side="bottom", fill="x", padx=14, pady=(2, 2))
        self._show_folders()

        self.explanation = tk.StringVar(master=dialog)
        ttk.Label(dialog, textvariable=self.explanation, wraplength=1030, justify="left").pack(
            side="bottom", fill="x", padx=14, pady=(0, 6))

        self.notebook = ttk.Notebook(dialog)
        self.notebook.pack(fill="both", expand=True, padx=14, pady=8)
        self.trees: dict[str, ttk.Treeview] = {}
        for name, title in _TABS:
            tab = ttk.Frame(self.notebook, padding=8)
            self.notebook.add(tab, text=f"{t(title)} ({len(self.rows[name])})")
            columns = _COLUMNS if name == "download" else _COLUMNS[:-1]
            tree = self.trees[name] = ttk.Treeview(
                tab, columns=[column for column, _key, _width in columns[1:]], show="tree headings",
                selectmode="browse")
            for column, key, width in columns:
                tree.heading(column, text=t(key) if key else "FOMOD")
                tree.column(column, width=width, minwidth=60)
            scroll = ttk.Scrollbar(tab, orient="vertical", command=tree.yview)
            tree.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            tree.pack(side="left", fill="both", expand=True)
            tree.tag_configure("link", foreground="#1769aa")
            for index, (mod, archive) in enumerate(self.rows[name]):
                tree.insert("", "end", iid=str(index), text=mod.folder,
                            tags=("link",) if is_web_link(archive.get("link", "")) else ())
            tree.bind("<<TreeviewSelect>>", lambda _event: self._show_selection())
            tree.bind("<Double-1>", self._double_click)
            if not self.rows[name]:
                tree.insert("", "end", iid="empty", text=t("archive_preflight_no_items"))
        self._refresh()
        first = next((index for index, (_mod, item) in enumerate(self.rows["download"])
                      if item["name"] not in plan.opened), 0)
        self._select("download", first)
        self.notebook.select(next((i for i, (name, _key) in enumerate(_TABS) if self.rows[name]), 0))
        self.notebook.bind("<<NotebookTabChanged>>", lambda _event: self._show_selection())
        self._show_selection()
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        dialog.bind("<Escape>", lambda _event: dialog.destroy())

    # ---- rows ----
    def _refresh(self) -> None:
        for name, rows in self.rows.items():
            tree = self.trees[name]
            for index, (mod, archive) in enumerate(rows):
                values = [
                    archive.get("name") or "—", format_size(int(archive["size"])) if archive else "—",
                    fomod_state_text(mod.fomod_state, self._t), self._t(_WAY_TEXT[self.plan.way(mod)]),
                ]
                if name == "download":
                    values.append(self._state(archive))
                tree.item(str(index), values=values)

    def _state(self, item: dict[str, Any]) -> str:
        if not is_web_link(item["link"]):
            return self._t("wj_manual_state_no_link")
        return self._t("wj_manual_state_opened") if item["name"] in self.plan.opened else ""

    def _current(self) -> tuple[str, int] | None:
        name = _TABS[self.notebook.index("current")][0]
        selected = self.trees[name].selection()
        return (name, int(selected[0])) if selected and selected[0] != "empty" else None

    def _select(self, name: str, index: int) -> None:
        if 0 <= index < len(self.rows[name]):
            tree = self.trees[name]
            tree.selection_set(str(index))
            tree.focus(str(index))
            tree.see(str(index))

    def _show_selection(self) -> None:
        current = self._current()
        mod = self.rows[current[0]][current[1]][0] if current else None
        keys = [key for key in (mod_explanation(self.plan, mod), recovery_note(mod)) if key] if mod else []
        self.explanation.set(f"{mod.folder}: {' '.join(self._t(key) for key in keys)}" if mod else "")

    # ---- pages and folders ----
    def _double_click(self, event: Any) -> None:
        if event.widget.identify_row(event.y):
            self.open_selected()

    def open_selected(self) -> None:
        """Open one page and move on, so repeated clicks walk through the list."""
        current = self._current()
        if not current:
            return
        name, index = current
        item = self.rows[name][index][1]
        if is_web_link(item.get("link", "")):
            webbrowser.open(item["link"])
            self.plan.opened.add(item["name"])
            self._refresh()
        if name == "download":
            self._select(name, index + 1)

    def _show_folders(self) -> None:
        self.folder_text.set(self._t(
            "wj_manual_folders", target=self.plan.downloads_root, folders="; ".join(self.folders) or "-"))

    def open_folder(self) -> None:
        if os.path.isdir(self.plan.downloads_root) and hasattr(os, "startfile"):
            os.startfile(self.plan.downloads_root)

    def add_folder(self) -> None:
        folder = filedialog.askdirectory(parent=self.window, title=self._t("wj_manual_add_folder"))
        if folder and folder not in self.folders:
            self.folders.append(folder)
            self._show_folders()

    def recheck(self) -> None:
        self.action = "recheck"
        self.window.destroy()

    def accept(self) -> None:
        if not self.plan.missing:
            self.action = "continue"
            self.window.destroy()


def show_wabbajack_plan_dialog(parent: tk.Misc, plan: WabbajackPlan, translate: Callable[..., str],
                               folders: list[str],
                               downloads: dict[str, Callable[[tk.Toplevel], Any]] | None = None) -> str:
    """Return "recheck", "continue" or an empty text after a cancellation."""
    dialog = WabbajackPlanDialog(parent, plan, translate, folders, downloads)
    dialog.window.grab_set()
    dialog.window.wait_window()
    return dialog.action
