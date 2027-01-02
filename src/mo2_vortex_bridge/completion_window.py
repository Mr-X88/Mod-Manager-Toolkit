# SPDX-License-Identifier: GPL-3.0-or-later
"""The one window that is shown at the end of a transfer, import or export.

It shows the content of summary.log in the language of the program: the result
first, then errors, user notifications, warnings and the mods with problems.
The complete summary.log follows at the end.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Callable, Iterable

from .privacy import redact_sensitive_text
from .user_notifications import USER_NOTIFICATION_NAME, user_notifications_notice

_ISSUE = re.compile(r"^\S+\s+(WARNING|ERROR|CRITICAL)\s+\[[^]]+\]\s+\[part=[^]]+\]\s+(.*)$")


def _summary_lines(log_dir: str | Path) -> list[str]:
    try:
        return (Path(log_dir) / "summary.log").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def read_logged_issues(log_dir: str | Path) -> tuple[list[str], list[str]]:
    """Return the warnings and errors of summary.log without their log prefix."""
    warnings: dict[str, str] = {}
    errors: dict[str, str] = {}
    for line in _summary_lines(log_dir):
        match = _ISSUE.match(line.strip())
        if match is None:
            continue
        # The exception behind a message stays in the log.
        text = match[2].split(" | Exception:")[0].removeprefix("Transfer warning:").strip()
        if text:
            (warnings if match[1] == "WARNING" else errors).setdefault(text.casefold(), text)
    return list(warnings.values()), list(errors.values())


def finished_with_issues(log_dir: str | Path) -> bool:
    """Return whether the run has warnings, errors or an incomplete result."""
    return any(read_logged_issues(log_dir)) or "Status: completed_with_warnings" in _summary_lines(log_dir)


def completion_segments(
    translate: Callable[[str], str], log_dir: str | Path | None, headline: str, facts: Iterable[str], *,
    errors: Iterable[str] = (), warnings: Iterable[str] = (), mods: Iterable[str] = (),
) -> list[tuple[str, str]]:
    """Return (text, tag) for the window; sections without content are left out."""
    logged_warnings, logged_errors = read_logged_issues(log_dir) if log_dir else ([], [])

    def merged(own: Iterable[str], logged: list[str]) -> list[str]:
        result = list(logged)
        for item in (str(value).strip() for value in own):
            # A log line can have words before the same message.
            if item and not any(item.casefold() in known.casefold() for known in result):
                result.append(item)
        return [redact_sensitive_text(item) for item in result]

    segments = [(headline, "headline"), ("\n".join(str(fact) for fact in facts if fact), "")]

    def section(title: str, lines: list[str], tag: str) -> None:
        if lines:
            segments.append((title, f"{tag} heading"))
            segments.append(("\n".join(lines), tag))

    def listed(key: str, items: list[str], tag: str) -> None:
        section(f"{translate(key)} ({len(items)})", [f"- {item}" for item in items], tag)

    listed("import_notice_error_label", merged(errors, logged_errors), "ERROR")
    notice = user_notifications_notice(log_dir, translate("user_notification_notice")) if log_dir else ""
    if notice:
        title, *lines = notice.splitlines()
        section(title, lines, USER_NOTIFICATION_NAME)
    listed("import_notice_warning_label", merged(warnings, logged_warnings), "WARNING")
    listed("transfer_warning_mods_group", [redact_sensitive_text(str(item)) for item in mods], "WARNING")
    summary = "\n".join(_summary_lines(log_dir)).strip() if log_dir else ""
    section("summary.log", [summary] if summary else [], "LOG")
    return [segment for segment in segments if segment[0]]


def segments_text(segments: list[tuple[str, str]]) -> str:
    """Return the text of the window."""
    text = ""
    for content, tag in segments:
        text += content + ("\n" if tag.endswith(("heading", "headline")) else "\n\n")
    return text.rstrip("\n")


def show_completion_window(
    parent: Any, translate: Callable[[str], str], title: str, segments: list[tuple[str, str]],
    log_dir: str | Path | None,
) -> None:
    """Show the result in one large text field and wait until the user closes it."""
    import tkinter as tk
    from tkinter import font as tkfont, ttk

    owner = parent.winfo_toplevel()
    dialog = tk.Toplevel(owner)
    dialog.withdraw()
    dialog.title(title)
    dialog.transient(owner)
    dialog.minsize(560, 320)

    footer = ttk.Frame(dialog, padding=(14, 8, 14, 12))
    footer.pack(side="bottom", fill="x")
    if any(tag.startswith(USER_NOTIFICATION_NAME) for _content, tag in segments):
        ttk.Label(
            footer, text=translate("user_notification_no_bug"), wraplength=860, justify="left", foreground="#0b5cad",
        ).pack(side="bottom", fill="x", pady=(8, 0))
    ok_button = ttk.Button(footer, text=translate("transfer_warning_close"), command=dialog.destroy)
    ok_button.pack(side="right", padx=(8, 0))
    if log_dir:
        ttk.Button(
            footer, text=translate("open_logs"), command=lambda: os.startfile(str(log_dir)),  # type: ignore[attr-defined]
        ).pack(side="right", padx=(8, 0))
        ttk.Label(
            footer, text=translate("transfer_warning_log_path").format(path=log_dir), wraplength=600, justify="left",
        ).pack(side="left", fill="x", expand=True)

    body = ttk.Frame(dialog, padding=(14, 14, 14, 4))
    body.pack(fill="both", expand=True)
    normal = tkfont.nametofont("TkDefaultFont").copy()
    size = abs(normal.cget("size"))
    normal.configure(size=size + 1)
    bold, large = normal.copy(), normal.copy()
    bold.configure(weight="bold")
    large.configure(weight="bold", size=size + 4)
    text = tk.Text(body, wrap="word", font=normal, width=96, height=10, padx=12, pady=10, spacing3=3, relief="solid",
                   borderwidth=1)
    scrollbar = ttk.Scrollbar(body, orient="vertical", command=text.yview)
    text.configure(yscrollcommand=scrollbar.set)
    scrollbar.pack(side="right", fill="y")
    text.pack(side="left", fill="both", expand=True)
    text.tag_configure("headline", font=large, spacing3=8)
    text.tag_configure("heading", font=bold)
    text.tag_configure("list", lmargin2=12)
    for name, colour in (("ERROR", "#b00020"), ("WARNING", "#9a6500"), (USER_NOTIFICATION_NAME, "#0b5cad"),
                         ("LOG", "#444444")):
        text.tag_configure(name, foreground=colour)
    for index, (content, tag) in enumerate(segments):
        # A tag name may contain spaces: "USER NOTIFICATION heading".
        heading = tag.endswith(" heading")
        tags = (tag.removesuffix(" heading"), "heading") if heading else (tag, "list") if tag else ()
        end = "\n" if heading or tag == "headline" else "" if index == len(segments) - 1 else "\n\n"
        text.insert("end", content + end, tags)
    text.configure(state="disabled")

    # As high as the content needs, at most 80 % of the screen. The lines are
    # only wrapped as they will be seen once the window exists with its width.
    dialog.attributes("-alpha", 0.0)
    width = min(900, int(dialog.winfo_screenwidth() * 0.9))
    dialog.geometry(f"{width}x400")
    dialog.deiconify()
    dialog.update()
    needed = text.count("1.0", "end", "update", "ypixels")
    needed = needed[0] if isinstance(needed, tuple) else needed or 0
    height = needed + 50 + footer.winfo_reqheight()
    height = max(340, min(height, int(dialog.winfo_screenheight() * 0.8)))
    x = max(0, owner.winfo_rootx() + (owner.winfo_width() - width) // 2)
    y = max(0, owner.winfo_rooty() + (owner.winfo_height() - height) // 2)
    y = min(y, max(0, dialog.winfo_screenheight() - height - 80))
    dialog.geometry(f"{width}x{height}+{x}+{y}")
    for key in ("<Escape>", "<Return>"):
        dialog.bind(key, lambda _event: dialog.destroy())
    dialog.attributes("-alpha", 1.0)
    dialog.grab_set()
    dialog.lift()
    ok_button.focus_set()
    dialog.wait_window()
