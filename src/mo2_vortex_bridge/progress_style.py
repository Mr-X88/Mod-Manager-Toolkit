"""Shared, theme-matched progress display used by every workflow."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any

from .localization import translate_progress_text, translate_source_text

# The Canvas uses the surrounding ttk frame colour rather than drawing a dark
# panel.  The bar track itself is intentionally light and stays still whenever
# the caller cannot provide a real completed/total count.
PROGRESS_BACKGROUND = "#f0f0f0"
PROGRESS_TRACK = "#dedede"
PROGRESS_FILL = "#08bd32"
PROGRESS_BORDER = "#a7a7a7"
PROGRESS_TEXT = "#202020"
PROGRESS_HEIGHT = 66
PROGRESS_LENGTH = 420


def progress_ratio(current: int, total: int) -> float:
    """Return a clamped ratio for a determinate progress value."""
    try:
        denominator = max(0, int(total))
        numerator = max(0, int(current))
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if denominator <= 0:
        return 0.0
    return min(1.0, numerator / denominator)


def _theme_frame_background(master: Any) -> str:
    """Resolve a background matching the parent ttk frame, with a safe fallback."""
    try:
        style = ttk.Style(master)
        background = style.lookup("TFrame", "background")
        if background:
            return str(background)
    except (tk.TclError, TypeError):
        pass
    try:
        background = master.winfo_toplevel().cget("background")
        if background:
            return str(background)
    except (tk.TclError, TypeError):
        pass
    return PROGRESS_BACKGROUND


class ProgressDisplay(ttk.Frame):
    """A light, theme-matched progress bar with no synthetic animation.

    ``set_progress`` displays only real completed/total values. ``set_indeterminate``
    keeps the operation caption visible but deliberately leaves the bar unfilled;
    there is no bouncing or pulsing segment. ``set_idle`` clears the caption and
    leaves a stationary, empty track.
    """

    def __init__(self, master: Any, *, textvariable: tk.StringVar | None = None,
                 height: int = PROGRESS_HEIGHT, width: int = PROGRESS_LENGTH,
                 **kwargs: Any) -> None:
        super().__init__(master, **kwargs)
        self._height = max(58, int(height))
        self._width = max(200, int(width))
        self._textvariable = textvariable
        self._status = translate_progress_text(textvariable.get()) if textvariable is not None else ""
        self._mode = "idle"
        self._current = 0
        self._total = 0
        # Optional replacement for the default right-side "N/M complete"
        # caption. The value used for the bar fill remains current/total.
        self._counter_text: str | None = None
        self._background = _theme_frame_background(master)
        self.canvas = tk.Canvas(
            self, width=self._width, height=self._height,
            background=self._background, highlightthickness=0,
            borderwidth=0, relief="flat",
        )
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<Configure>", self._on_resize)
        self._trace_id: str | None = None
        if textvariable is not None:
            try:
                self._trace_id = textvariable.trace_add("write", self._on_textvariable_changed)
            except (AttributeError, tk.TclError):
                self._trace_id = None
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._draw()

    def set_status(self, status: str) -> None:
        """Update the status caption without changing the progress mode."""
        self._status = translate_progress_text(status or "")
        self._draw()

    def set_progress(
        self, current: int, total: int, status: str | None = None,
        *, counter_text: str | None = None,
    ) -> None:
        """Show the percentage bar and an optional independent counter caption.

        ``counter_text`` only replaces the small caption at the top-right. It
        never participates in the progress ratio or the percentage rendered
        inside the bar.
        """
        try:
            self._total = max(0, int(total))
            self._current = max(0, min(int(current), self._total)) if self._total else 0
        except (TypeError, ValueError, OverflowError):
            self._total = 0
            self._current = 0
        if status is not None:
            self._status = translate_progress_text(status)
        elif self._textvariable is not None:
            self._status = translate_progress_text(self._textvariable.get())
        self._counter_text = None if counter_text is None else str(counter_text)
        self._mode = "determinate" if self._total > 0 else "indeterminate"
        self._draw()

    def set_indeterminate(self, status: str | None = None) -> None:
        """Show activity text without inventing or animating progress."""
        if status is not None:
            self._status = translate_progress_text(status)
        elif self._textvariable is not None:
            self._status = translate_progress_text(self._textvariable.get())
        self._counter_text = None
        self._mode = "indeterminate"
        self._draw()

    def set_idle(self, status: str | None = None) -> None:
        """Return to a blank, stationary progress display."""
        self._status = translate_progress_text(status or "")
        self._counter_text = None
        self._mode = "idle"
        self._current = 0
        self._total = 0
        self._draw()

    def _on_textvariable_changed(self, *_args: Any) -> None:
        try:
            self._status = translate_progress_text(self._textvariable.get()) if self._textvariable is not None else ""
            self._draw()
        except tk.TclError:
            return

    def _on_resize(self, _event: Any = None) -> None:
        self._draw()

    def _draw(self) -> None:
        try:
            if not self.canvas.winfo_exists():
                return
            actual_width = self.canvas.winfo_width()
            width = max(200, actual_width if actual_width > 1 else self._width)
            height = max(58, self.canvas.winfo_height(), self._height)
            self.canvas.delete("all")
            self.canvas.configure(background=self._background)
            margin = 7
            top = 33
            bottom = height - 7
            left = margin
            right = width - margin
            count_text = (
                self._counter_text
                if self._counter_text is not None
                else (f"{self._current}/{self._total} {translate_source_text('complete')}" if self._mode == "determinate" else "")
            )
            status_width = max(80, width - 16 - (len(count_text) * 7 if count_text else 0))
            display_status = self._status if self._mode != "idle" else ""
            if display_status:
                self.canvas.create_text(
                    left, 16, anchor="w", text=display_status,
                    fill=PROGRESS_TEXT, font=("Segoe UI", 9), width=status_width,
                )
            if count_text:
                self.canvas.create_text(
                    right, 16, anchor="e", text=count_text,
                    fill=PROGRESS_TEXT, font=("Segoe UI", 9),
                )

            self.canvas.create_rectangle(
                left, top, right, bottom, fill=PROGRESS_TRACK,
                outline=PROGRESS_BORDER, width=1,
            )
            inner_left = left + 2
            inner_top = top + 2
            inner_right = right - 2
            inner_bottom = bottom - 2
            inner_width = max(1, inner_right - inner_left)
            if self._mode == "determinate" and self._total > 0:
                ratio = progress_ratio(self._current, self._total)
                fill_width = int(inner_width * ratio)
                if fill_width > 0:
                    self.canvas.create_rectangle(
                        inner_left, inner_top, inner_left + fill_width, inner_bottom,
                        fill=PROGRESS_FILL, outline=PROGRESS_FILL,
                    )
                self.canvas.create_text(
                    (left + right) / 2, (top + bottom) / 2,
                    text=f"{int(round(ratio * 100))}%", fill=PROGRESS_TEXT,
                    font=("Segoe UI", 9),
                )
            # Indeterminate and idle states intentionally contain no green
            # moving segment or placeholder caption.
        except tk.TclError:
            return

    def _on_destroy(self, event: Any) -> None:
        if event.widget is not self:
            return
        if self._textvariable is not None and self._trace_id is not None:
            try:
                self._textvariable.trace_remove("write", self._trace_id)
            except (tk.TclError, AttributeError):
                pass
            self._trace_id = None
