"""Tk dialog for the shared three-category Archive file Installer preflight."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk, messagebox
import webbrowser
from typing import Any, Callable


def show_archive_preflight_dialog(
    parent: tk.Misc,
    plan: dict[str, Any],
    translate: Callable[..., str] | None = None,
) -> bool:
    """Show all selected mods before downloads/installations begin.

    Returns True only after the user explicitly starts the job. Closing the
    dialog is equivalent to Cancel, so no download or installation is started.
    """
    tr = translate or (lambda key, **kwargs: key)

    def label(key: str, fallback: str) -> str:
        try:
            value = tr(key)
            return value if value and value != key else fallback
        except Exception:
            return fallback

    categories = plan.get("categories") if isinstance(plan.get("categories"), dict) else {}
    counts = plan.get("counts") if isinstance(plan.get("counts"), dict) else {}
    tabs = [
        ("alreadyInstalled", "archive_preflight_category_installed", "Already installed"),
        ("archiveAvailable", "archive_preflight_category_local", "Archive available locally"),
        ("downloadRequired", "archive_preflight_category_download", "Download required"),
        ("blockedManual", "archive_preflight_manual", "Manual review / blocked"),
    ]
    dialog = tk.Toplevel(parent)
    dialog.title(label("archive_preflight_title", "Archive file Installer – Preflight"))
    dialog.transient(parent.winfo_toplevel())
    dialog.geometry("900x560")
    dialog.minsize(720, 420)
    dialog.grab_set()
    accepted = {"value": False}

    summary = ttk.Frame(dialog, padding=(14, 12, 14, 6))
    summary.pack(fill="x")
    ttk.Label(
        summary,
        text=label("archive_preflight_summary", "Review the three installation categories before starting downloads and installations."),
        wraplength=850,
    ).pack(anchor="w")
    stats = (
        f"{label('archive_preflight_category_installed', 'Already installed')}: {int(counts.get('alreadyInstalled', 0) or 0)}    "
        f"{label('archive_preflight_category_local', 'Archive available locally')}: {int(counts.get('archiveAvailable', 0) or 0)}    "
        f"{label('archive_preflight_category_download', 'Download required')}: {int(counts.get('downloadRequired', 0) or 0)}    "
        f"{label('archive_preflight_manual', 'Manual review / blocked')}: {int(counts.get('blockedManual', 0) or 0)}"
    )
    ttk.Label(summary, text=stats, font=("TkDefaultFont", 9, "bold")).pack(anchor="w", pady=(8, 2))

    local_count = int(counts.get("archiveAvailable", 0) or 0)
    if local_count and not int(counts.get("downloadRequired", 0) or 0):
        ttk.Label(summary, wraplength=850, foreground="#207227", text=label(
            "archive_preflight_nothing_to_download",
            "No downloads are needed. Archives already on this PC that will be installed: {count}",
        ).replace("{count}", str(local_count))).pack(anchor="w", pady=(4, 0))

    notebook = ttk.Notebook(dialog)
    notebook.pack(fill="both", expand=True, padx=14, pady=8)
    for key, translation_key, fallback_title in tabs:
        items = categories.get(key, []) if key != "blockedManual" else plan.get("blockedManual", [])
        items = [item for item in items if isinstance(item, dict)]
        tab = ttk.Frame(notebook, padding=8)
        notebook.add(tab, text=f"{label(translation_key, fallback_title)} ({len(items)})")
        columns = ("version", "archive", "status")
        tree = ttk.Treeview(tab, columns=columns, show="tree headings", selectmode="browse")
        tree.heading("#0", text=label("archive_preflight_mod", "Mod"))
        tree.heading("version", text=label("archive_preflight_version", "Version"))
        tree.heading("archive", text=label("archive_preflight_archive", "Archive file"))
        tree.heading("status", text=label("archive_preflight_status", "Status / note"))
        tree.column("#0", width=260, minwidth=160)
        tree.column("version", width=100, minwidth=75)
        tree.column("archive", width=260, minwidth=140)
        tree.column("status", width=220, minwidth=120)
        scroll = ttk.Scrollbar(tab, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        for index, item in enumerate(items):
            name = str(item.get("name") or item.get("modRef") or "Unknown mod")
            # The matching result says nothing about a mod that will be installed.
            status = "Nexus download queued" if item.get("downloadRequired") else (
                "Ready" if key == "archiveAvailable" else str(item.get("reason") or "Ready"))
            iid = f"{key}-{index}"
            tree.insert("", "end", iid=iid, text=name, values=(
                str(item.get("version") or "—"),
                str(item.get("archiveFileName") or "—"),
                status,
            ))
            if item.get("modPageUrl"):
                tree.item(iid, tags=("link",))
                tree.tag_configure("link", foreground="#1769aa")
        def open_link(_event, tv=tree, rows=items):
            selected = tv.selection()
            if not selected:
                return
            try:
                index = int(selected[0].rsplit("-", 1)[1])
                url = rows[index].get("modPageUrl")
                if url:
                    webbrowser.open(str(url), new=2)
            except (ValueError, IndexError, OSError):
                return
        tree.bind("<Double-1>", open_link)
        if not items:
            ttk.Label(tab, text=label("archive_preflight_no_items", "No mods in this category.")).pack(anchor="w", pady=12)

    # Open the mods that still need something, not the ones that are already installed.
    for index, (key, _translation_key, _fallback) in enumerate(tabs):
        if key in {"archiveAvailable", "downloadRequired"} and categories.get(key):
            notebook.select(index)
    if counts.get("blockedManual", 0):
        warning = ttk.Label(
            dialog,
            text=label("archive_preflight_blocked_warning", "Some mods need manual review. They will not be counted as downloaded or installed."),
            foreground="#9a5b00", wraplength=850,
        )
        warning.pack(anchor="w", padx=14, pady=(0, 6))

    footer = ttk.Frame(dialog, padding=(14, 4, 14, 12))
    footer.pack(fill="x")

    def start() -> None:
        accepted["value"] = True
        dialog.destroy()

    def cancel() -> None:
        dialog.destroy()

    ttk.Button(footer, text=label("archive_preflight_cancel", "Cancel"), command=cancel).pack(side="right")
    ttk.Button(footer, text=label("archive_preflight_start", "Start downloads and installations"), command=start).pack(side="right", padx=(0, 8))
    dialog.protocol("WM_DELETE_WINDOW", cancel)
    dialog.bind("<Escape>", lambda _event: cancel())
    dialog.bind("<Return>", lambda _event: start())
    dialog.wait_window()
    return bool(accepted["value"])


def show_fomod_enrichment_dialog(
    parent: tk.Misc,
    plan: dict[str, Any],
    translate: Callable[..., str] | None = None,
) -> str:
    """Ask once whether collected FOMOD candidates may be reconstructed.

    The dialog is intentionally shown only after the caller has completed its
    full source/archive scan.  It does not start work itself; the worker receives
    one of ``yes``, ``no`` or ``cancel`` and controls the subsequent phase.
    """
    tr = translate or (lambda key, **kwargs: key)

    def label(key: str, fallback: str) -> str:
        try:
            value = tr(key)
            return value if value and value != key else fallback
        except Exception:
            return fallback

    candidates = [item for item in (plan.get("candidates") or []) if isinstance(item, dict)]
    result = {"decision": "cancel"}
    dialog = tk.Toplevel(parent)
    dialog.title(label("fomod_enrichment_title", "FOMOD selection recovery"))
    dialog.transient(parent.winfo_toplevel())
    dialog.geometry("820x470")
    dialog.minsize(680, 360)
    dialog.grab_set()

    body = ttk.Frame(dialog, padding=14)
    body.pack(fill="both", expand=True)
    source_name = str(plan.get("sourceManager") or "Source")
    intro = label(
        "fomod_enrichment_summary",
        "The following mods have a valid FOMOD archive but no complete saved selection. "
        "Should MMT reconstruct the selections from the installed mod files and original archives, "
        "and add the recovered data to the source manager metadata?",
    )
    ttk.Label(body, text=f"{source_name}: {intro}", wraplength=770, justify="left").pack(anchor="w", pady=(0, 10))

    # Wabbajack has an additional local-input report. When a reconstruction
    # decision is required, show those gaps in this same dialog rather than
    # opening a second warning window for the same modpack.
    availability = plan.get("wabbajackAvailability") if isinstance(plan.get("wabbajackAvailability"), dict) else {}
    input_gaps = [item for item in (availability.get("localInputGaps") or []) if isinstance(item, dict)]
    if input_gaps:
        gap_frame = ttk.LabelFrame(
            body,
            text=label("wj_fomod_local_inputs_missing_title", "Wabbajack: missing local FOMOD inputs"),
            padding=6,
        )
        gap_frame.pack(fill="x", pady=(0, 8))
        gap_text = tk.Text(gap_frame, height=min(6, max(2, len(input_gaps))), wrap="word", state="normal")
        gap_text.pack(fill="x", expand=False)
        for item in input_gaps:
            mod_name = str(item.get("modName") or item.get("modFolder") or "Unknown mod")
            missing_parts: list[str] = []
            installed = item.get("installedModFiles") if isinstance(item.get("installedModFiles"), dict) else {}
            if installed.get("state") != "present":
                missing_parts.append(f"installed mod files: {installed.get('state') or 'missing'}")
            archives = item.get("originalArchives") if isinstance(item.get("originalArchives"), list) else []
            for archive in archives:
                if not isinstance(archive, dict) or archive.get("state") == "verified":
                    continue
                state = str(archive.get("state") or "unverified")
                archive_name = str(archive.get("archiveName") or "unresolved archive")
                missing_parts.append(f"archive {archive_name}: {state}")
            embedded_state = str(item.get("fomodPlusEmbeddedState") or "not_present")
            embedded = "complete embedded FOMOD Plus data" if item.get("fomodPlusEmbeddedRecordAvailable") else f"embedded FOMOD Plus: {embedded_state}"
            gap_text.insert("end", f"- {mod_name}: {', '.join(missing_parts) or 'local inputs incomplete'}; {embedded}\n")
        gap_text.configure(state="disabled")

    tree_frame = ttk.Frame(body)
    tree_frame.pack(fill="both", expand=True)
    columns = ("archive", "state", "identity")
    tree = ttk.Treeview(tree_frame, columns=columns, show="tree headings", selectmode="browse")
    tree.heading("#0", text=label("fomod_enrichment_mod", "Mod"))
    tree.heading("archive", text=label("fomod_enrichment_archive", "Original archive"))
    tree.heading("state", text=label("fomod_enrichment_state", "Saved selection"))
    tree.heading("identity", text=label("fomod_enrichment_identity", "ModuleConfig SHA-256"))
    tree.column("#0", width=230, minwidth=150)
    tree.column("archive", width=245, minwidth=150)
    tree.column("state", width=115, minwidth=90)
    tree.column("identity", width=220, minwidth=130)
    scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=scrollbar.set)
    tree.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")
    for index, item in enumerate(candidates):
        digest = str(item.get("moduleConfigSha256") or "")
        tree.insert("", "end", iid=f"candidate-{index}", text=str(item.get("modName") or "Unknown mod"),
                    values=(str(item.get("archiveName") or "—"),
                            str(item.get("selectionState") or "missing"),
                            digest[:16] + ("…" if len(digest) > 16 else "") if digest else "—"))
    footer = ttk.Frame(body)
    footer.pack(fill="x", pady=(12, 0))

    def decide(value: str) -> None:
        result["decision"] = value
        dialog.destroy()

    ttk.Button(footer, text=label("fomod_enrichment_cancel", "Cancel"),
               command=lambda: decide("cancel")).pack(side="right")
    ttk.Button(footer, text=label("fomod_enrichment_no", "No"),
               command=lambda: decide("no")).pack(side="right", padx=(0, 8))
    ttk.Button(footer, text=label("fomod_enrichment_yes", "Yes, reconstruct and save"),
               command=lambda: decide("yes")).pack(side="right", padx=(0, 8))
    dialog.protocol("WM_DELETE_WINDOW", lambda: decide("cancel"))
    dialog.bind("<Escape>", lambda _event: decide("cancel"))
    dialog.wait_window()
    return str(result["decision"])


def show_mo2_fomod_plus_notice(
    parent: tk.Misc,
    diagnostics: dict[str, Any],
    translate: Callable[..., str] | None = None,
) -> None:
    """Notify only when MO2 FOMOD Plus or its per-mod saved data was not detected."""
    if not isinstance(diagnostics, dict) or not diagnostics.get("notificationRequired"):
        return
    tr = translate or (lambda key, **kwargs: key)

    def label(key: str, fallback: str) -> str:
        try:
            value = tr(key)
            return value if value and value != key else fallback
        except Exception:
            return fallback

    plugin_detected = bool(diagnostics.get("pluginDetected"))
    data_detected = bool(diagnostics.get("dataRecordDetected"))
    plugin_text = label("fomod_plus_detected", "Detected") if plugin_detected else label("fomod_plus_not_detected", "Not detected")
    data_text = label("fomod_plus_dataset_detected", "Detected") if data_detected else label("fomod_plus_dataset_not_detected", "Not detected")
    partial_count = int(diagnostics.get("partialDataRecordCount", 0) or 0)
    details = (
        f"{label('fomod_plus_plugin_status', 'FOMOD Plus plugin')}: {plugin_text}\n"
        f"{label('fomod_plus_data_status', 'Per-mod FOMOD Plus selection data')}: {data_text}"
    )
    if partial_count:
        details += "\n" + label(
            "fomod_plus_partial_note",
            f"Partial saved records detected: {partial_count}. They remain partial and are not treated as complete selections.",
        )
    messagebox.showinfo(
        label("fomod_plus_notice_title", "MO2 FOMOD Plus detection"),
        details, parent=parent,
    )
