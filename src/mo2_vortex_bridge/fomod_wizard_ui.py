# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
"""Tk window for the pages of a FOMOD installer."""
from __future__ import annotations

import tkinter as tk
from collections.abc import Callable
from tkinter import ttk
from typing import Any

from .archive_installer import SKIP_ALL
from .fomod_wizard import FomodWizard, Group

_MARKED = {"required", "recommended", "notusable"}


class _WizardWindow(tk.Toplevel):
    def __init__(self, parent: tk.Misc, mod_name: str, wizard: FomodWizard, translate: Callable[..., str]):
        super().__init__(parent)
        self.wizard, self._t = wizard, translate
        self.result: Any = None
        self.title(translate("fomod_wizard_title").format(mod=mod_name))
        self.transient(parent.winfo_toplevel())
        self.geometry("900x600")
        self.minsize(640, 420)

        head = ttk.Frame(self, padding=(14, 12, 14, 4))
        head.pack(fill="x")
        ttk.Label(head, text=mod_name, font=("TkDefaultFont", 11, "bold")).pack(anchor="w")
        ttk.Label(head, text=translate("fomod_wizard_note"), wraplength=850).pack(anchor="w")
        self.page_title = ttk.Label(head, font=("TkDefaultFont", 10, "bold"))
        self.page_title.pack(anchor="w", pady=(8, 0))

        foot = ttk.Frame(self, padding=(14, 4, 14, 12))
        foot.pack(side="bottom", fill="x")
        ttk.Button(foot, text=translate("fomod_wizard_skip"), command=self.destroy).pack(side="left")
        ttk.Button(foot, text=translate("fomod_wizard_skip_all"), command=self._skip_all).pack(side="left", padx=8)
        self.next_button = ttk.Button(foot, command=self._next)
        self.next_button.pack(side="right")
        self.back_button = ttk.Button(foot, text=translate("fomod_wizard_back"), command=self._back)
        self.back_button.pack(side="right", padx=8)
        self.message = ttk.Label(self, foreground="#9a5b00", padding=(14, 0))
        self.message.pack(side="bottom", fill="x")

        body = ttk.PanedWindow(self, orient="horizontal")
        body.pack(fill="both", expand=True, padx=14, pady=6)
        left = ttk.Frame(body)
        self.canvas = tk.Canvas(left, highlightthickness=0, background=ttk.Style(self).lookup("TFrame", "background"))
        scroll = ttk.Scrollbar(left, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.options = ttk.Frame(self.canvas)
        inside = self.canvas.create_window(0, 0, anchor="nw", window=self.options)
        self.options.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda event: self.canvas.itemconfigure(inside, width=event.width))
        self.bind("<MouseWheel>", self._scroll)
        self.description = tk.Text(body, wrap="word", width=36, state="disabled", relief="flat", padx=8, pady=6)
        body.add(left, weight=3)
        body.add(self.description, weight=2)

        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.bind("<Escape>", lambda _event: self.destroy())
        self._variables: list[tk.Variable] = []
        self.index = -1
        self._show(wizard.neighbour(-1, 1))

    def _scroll(self, event: Any) -> None:
        if event.widget is not self.description and self.options.winfo_height() > self.canvas.winfo_height():
            self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def _describe(self, text: str) -> None:
        self.description.configure(state="normal")
        self.description.delete("1.0", "end")
        self.description.insert("1.0", text)
        self.description.configure(state="disabled")

    def _show(self, index: int | None) -> None:
        """Show a page; without a visible page the choice is complete."""
        if index is None:
            self.result = self.wizard.answers()
            self.destroy()
            return
        self.index = index
        self.wizard.prepare(index)
        self._draw()
        self.canvas.yview_moveto(0)

    def _draw(self) -> None:
        page = self.wizard.pages[self.index]
        for child in self.options.winfo_children():
            child.destroy()
        self._variables.clear()
        self.page_title.configure(text=page.name)
        self.message.configure(text="")
        self._describe("")
        for group in page.groups:
            self._draw_group(group)
        self.back_button.state(["!disabled" if self.wizard.neighbour(self.index, -1) is not None else "disabled"])
        self._update_next()

    def _draw_group(self, group: Group) -> None:
        frame = ttk.LabelFrame(self.options, text=group.name, padding=6)
        frame.pack(fill="x", pady=(0, 8), padx=(0, 6))
        kinds = self.wizard.kinds(self.index, group)
        chosen = tk.IntVar(self, min(group.chosen, default=-1))
        self._variables.append(chosen)
        locked = group.single and "required" in kinds
        if group.kind == "selectatmostone":
            ttk.Radiobutton(frame, text=self._t("fomod_wizard_none"), variable=chosen, value=-1,
                            state="disabled" if locked else "normal",
                            command=lambda: self._choose(group, None, True)).pack(anchor="w")
        for number, (option, kind) in enumerate(zip(group.options, kinds)):
            text = f"{option.name}  ({self._t('fomod_wizard_' + kind)})" if kind in _MARKED else option.name
            fixed = locked or kind in {"required", "notusable"} or group.kind == "selectall"
            if group.single:
                button: ttk.Widget = ttk.Radiobutton(
                    frame, text=text, variable=chosen, value=number, command=lambda n=number: self._choose(group, n, True))
            else:
                checked = tk.BooleanVar(self, number in group.chosen)
                self._variables.append(checked)
                button = ttk.Checkbutton(
                    frame, text=text, variable=checked,
                    command=lambda n=number, value=checked: self._choose(group, n, value.get()))
            button.configure(state="disabled" if fixed else "normal")
            button.pack(anchor="w")
            for event in ("<Enter>", "<FocusIn>"):
                button.bind(event, lambda _event, value=option: self._describe(f"{value.name}\n\n{value.description}"))

    def _choose(self, group: Group, number: int | None, selected: bool) -> None:
        self.wizard.choose(self.index, group, number, selected)
        self.message.configure(text="")
        self._update_next()

    def _update_next(self) -> None:
        last = self.wizard.neighbour(self.index, 1) is None
        self.next_button.configure(text=self._t("fomod_wizard_install" if last else "fomod_wizard_next"))

    def _next(self) -> None:
        group = self.wizard.problem(self.index)
        if group is not None:
            self.message.configure(text=self._t("fomod_wizard_incomplete").format(group=group.name))
            return
        self._show(self.wizard.neighbour(self.index, 1))

    def _back(self) -> None:
        previous = self.wizard.neighbour(self.index, -1)
        if previous is not None:
            self._show(previous)

    def _skip_all(self) -> None:
        self.result = SKIP_ALL
        self.destroy()


def show_fomod_wizard(parent: tk.Misc, job: dict[str, Any], wizard: FomodWizard, translate: Callable[..., str]) -> Any:
    """Return the answers, None if the mod is skipped, or ``SKIP_ALL``."""
    if wizard.neighbour(-1, 1) is None:
        return wizard.answers()  # every page is hidden by its condition
    window = _WizardWindow(parent, str(job.get("sourceModName") or job.get("modName") or ""), wizard, translate)
    window.grab_set()
    window.focus_set()
    window.wait_window()
    window._variables.clear()  # they must be freed here, not in a worker thread
    return window.result
