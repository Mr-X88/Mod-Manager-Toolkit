"""Tkinter UI for profile transfer and selected-data bundle import/export."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import os
import queue
import re
import sys
import tempfile
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any

from .app_paths import data_root, package_data, resource_root
from .version import APP_VERSION, app_display_name
from .localization import (
    configure_localization, set_language, translate_source_text as _tr_source,
    refresh_status_if_default,
)
from .localization_quality import (
    LONG_TEXT_PLACEHOLDER_PATTERN, UI_TEXT_PLACEHOLDER_PATTERN, NON_TRANSLATABLE_PRODUCT_BRAND_KEYS,
    NON_TRANSLATABLE_EXACT_KEYS_BY_LOCALE,
    load_language_json, format_fields, discover_active_translation_keys,
)
from .logging_setup import finish_run, start_run, write_summary
from .user_notifications import USER_NOTIFICATION_NAME, log_level_tag
from .privacy import redact_sensitive_text, expand_restore_path
from .selection import DEFAULT_SELECTION
from .profile_summary import format_source_profile_counts
from .transfer import resolve_mo2_instance
from .mo2_instance import detect_mo2_instance, remember_mo2_instance
from .backup_manager import (create_manager_backup, default_backup_directory, inspect_manager_backup, restore_manager_backup)
from .progress_steps import StepNumbers
from .progress_style import ProgressDisplay
from .manager_dialogs import (
    confirm_and_close_running_mod_managers, close_manager_from_guard_error,
    request_manager_close_async,
)
from .vortex_files import resolve_vortex_user_data_folder, is_vortex_user_data_folder


class QueueLogHandler(logging.Handler):
    """Forward useful log lines to the GUI without flooding it with trace dumps.

    Filtering is local to this queue handler only. File handlers still receive
    the original records, and WARNING/ERROR/CRITICAL records are never hidden.
    """

    GUI_TRACE_PREFIXES = (
        "Transfer sample trace (alphabetically first active source mod):",
        "END-OF-RUN TRANSFER SAMPLE TRACE",
        "DEPENDENCY-RULE PORTABLE-FIVE-FIELD MATCH TRACE:",
        "Vortex rule diagnostic:",
        "Vortex rule diagnostic summary:",
        "Applied Vortex->MO2 rule using shared Mod Matching:",
    )

    def __init__(self, output_queue: queue.Queue):
        super().__init__(logging.DEBUG)
        self.output_queue = output_queue
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s  %(message)s", "%H:%M:%S"))

    @classmethod
    def _is_gui_trace_noise(cls, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING:
            return False
        try:
            message = record.getMessage()
        except Exception:
            return False
        return message.startswith(cls.GUI_TRACE_PREFIXES)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self._is_gui_trace_noise(record):
                return
            self.output_queue.put(("log", redact_sensitive_text(self.format(record)), record.levelno))
        except Exception:
            self.handleError(record)


CLEANUP_OPTION_DESCRIPTIONS = {  # in the order of the window
    "mode_disabled": "cleanup_disabled_description",
    "mode_all": "cleanup_all_description",
    "mode_not_installed": "cleanup_not_installed_description",
    "game_category": "cleanup_game_category_description",
    "category_and_folder": "cleanup_category_and_folder_description",
}


def _project_root() -> Path:
    return data_root()


def _default_output_path(project_root: Path, when: datetime | None = None) -> Path:
    """Return a timestamped profile-folder path without silently reusing an existing export."""
    moment = when or datetime.now()
    profile_dir = project_root / "profile"
    stem = f"Vortex_Profile_{moment.strftime('%d_%m_%Y_%H_%M')}"
    candidate = profile_dir / f"{stem}.mvtb"
    index = 1
    while candidate.exists() or candidate.with_suffix(".json").exists():
        candidate = profile_dir / f"{stem}_{index:02d}.mvtb"
        index += 1
    return candidate


def _category_and_folder_selected(app: Any) -> bool:
    variable = getattr(app, "cleanup_category_and_folder_var", None)
    return variable is not None and bool(variable.get())


def _clear_category_and_folder(app: Any) -> None:
    variable = getattr(app, "cleanup_category_and_folder_var", None)
    if variable is not None:
        variable.set(False)


def _cleanup_has_work(plan: Any) -> bool:
    """Tell whether a cleanup preview contains anything that can still be deleted."""
    if not isinstance(plan, dict):
        return False
    summary = plan.get("summary") or {}
    if summary.get("delete_count") or summary.get("path_count") or plan.get("delete") or plan.get("paths_to_trash"):
        return True
    if plan.get("manager") != "Vortex":
        return False
    return bool(
        plan.get("mode") == "all"
        and (plan.get("vortex_full_reset_profile_prefixes") or plan.get("vortex_full_reset_settings_prefixes"))
        or plan.get("vortex_forget_game")
        and (plan.get("vortex_forget_game_delete_prefixes") or plan.get("vortex_forget_game_patch")
             or plan.get("vortex_game_category_manifest_path"))
    )


def infer_cleanup_vortex_instance_number(path: str | Path | None) -> int | None:
    """Return the explicit Vortex instance number represented by a user-data path.

    Unlike the transfer dialog's convenience inference, this helper returns
    ``None`` for arbitrary folders so a custom path is never silently treated
    as Instance1.
    """
    raw = str(path or "").strip().strip('"')
    if not raw:
        return None
    try:
        candidate = Path(raw).expanduser().resolve()
        if candidate.name.casefold() == "state.v2":
            candidate = candidate.parent
        match = re.fullmatch(r"Instance(10|[2-9])", candidate.name, flags=re.IGNORECASE)
        if match:
            return int(match.group(1))
        from .transfer_gui import default_vortex_user_data_root
        if os.path.normcase(str(candidate)).casefold() == os.path.normcase(
            str(default_vortex_user_data_root())
        ).casefold():
            return 1
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def cleanup_vortex_instance_user_data_path(
    instance_number: int,
    *,
    anchor_paths: tuple[str | Path | None, ...] | list[str | Path | None] = (),
    vortex_executable: str | Path | None = None,
) -> Path:
    """Resolve one of the ten Vortex user-data roots without creating it.

    Existing InstanceN selections anchor the sibling ``Vortex Data`` folder,
    preserving custom Vortex installation locations. The selected Vortex.exe
    is used when available. If no installation context can be detected or
    selected, resolution fails instead of guessing a machine-specific path.
    """
    number = int(instance_number)
    if number < 1 or number > 10:
        raise ValueError("Vortex instance selection must be between 1 and 10.")
    from .transfer_gui import default_vortex_user_data_root, vortex_instance_user_data_path
    if number == 1:
        return default_vortex_user_data_root()

    for raw in anchor_paths:
        value = str(raw or "").strip().strip('"')
        if not value:
            continue
        try:
            anchor = Path(value).expanduser().resolve()
            if anchor.name.casefold() == "state.v2":
                anchor = anchor.parent
            if anchor.name.casefold() == "vortex data":
                return (anchor / f"Instance{number}").resolve()
            if re.fullmatch(r"Instance(?:10|[2-9])", anchor.name, flags=re.IGNORECASE):
                return (anchor.parent / f"Instance{number}").resolve()
            # Accept either the outer install root or nested application root when Vortex Data exists.
            sibling = anchor.parent / "Vortex Data"
            child = anchor / "Vortex Data"
            if sibling.is_dir():
                return (sibling / f"Instance{number}").resolve()
            if child.is_dir():
                return (child / f"Instance{number}").resolve()
        except (OSError, RuntimeError, ValueError):
            continue
    return vortex_instance_user_data_path(number, vortex_executable or None)



# One record per game identity. Storefronts are grouped into a compact comma-separated
# column; Xbox means the Windows Xbox app / PC Game Pass only, never a console.
# Manager notes describe installation constraints, not a blanket feature guarantee.
INFO_GAME_COVERAGE: tuple[tuple[str, str, str, str], ...] = (
    ("The Elder Scrolls III: Morrowind", "info_dlc_morrowind", "Steam, GOG", "info_manager_standard"),
    ("The Elder Scrolls IV: Oblivion", "info_dlc_oblivion", "Steam, GOG", "info_manager_standard"),
    ("The Elder Scrolls V: Skyrim Legendary Edition", "info_dlc_skyrim", "Steam", "info_manager_standard"),
    ("The Elder Scrolls V: Skyrim Special Edition", "info_dlc_skyrim", "Steam, GOG, Epic, Xbox", "info_manager_xbox_limited"),
    ("The Elder Scrolls V: Skyrim VR", "info_dlc_skyrim", "Steam", "info_manager_standard"),
    ("The Elder Scrolls Online", "info_dlc_teso", "Steam", "info_manager_standard"),
    ("Fallout 3", "info_dlc_fallout3", "Steam, GOG", "info_manager_standard"),
    ("Fallout: New Vegas", "info_dlc_falloutnv", "Steam, GOG, Epic", "info_manager_standard"),
    ("Fallout 4", "info_dlc_fallout4", "Steam, GOG, Xbox", "info_manager_xbox_limited"),
    ("Fallout 4 VR", "info_dlc_fallout4vr", "Steam", "info_manager_standard"),
    ("Starfield", "info_dlc_starfield", "Steam, Xbox", "info_manager_xbox_limited"),
    ("Enderal: Forgotten Stories", "info_dlc_none", "Steam, GOG", "info_manager_standard"),
    ("Enderal: Forgotten Stories (Special Edition)", "info_dlc_none", "Steam, GOG", "info_manager_standard"),
    ("Cyberpunk 2077", "info_dlc_cyberpunk", "Steam, GOG, Epic", "info_manager_standard"),
    ("Dragon Age: Origins", "info_dlc_dragonage", "Steam, GOG, EA app", "info_manager_standard"),
    ("Darkest Dungeon", "info_dlc_darkestdungeon", "Steam, GOG", "info_manager_standard"),
    ("Dark Souls", "info_dlc_darksouls", "Steam", "info_manager_standard"),
    ("Divinity: Original Sin 2", "info_dlc_divinity", "Steam, GOG", "info_manager_standard"),
    ("Kerbal Space Program", "info_dlc_kerbal", "Steam", "info_manager_standard"),
    ("Kingdom Come: Deliverance", "info_dlc_kingdomcome", "Steam, GOG, Epic", "info_manager_standard"),
    ("Mount & Blade II: Bannerlord", "info_dlc_bannerlord", "Steam, GOG, Epic", "info_manager_standard"),
    ("No Man's Sky", "info_dlc_nomanssky", "Steam, GOG, Xbox", "info_manager_xbox_limited"),
    ("Stardew Valley", "info_dlc_stardew", "Steam, GOG", "info_manager_standard"),
    ("The Witcher 3: Wild Hunt", "info_dlc_witcher", "Steam, GOG, Epic", "info_manager_standard"),
    ("Valheim", "info_dlc_valheim", "Steam, Xbox", "info_manager_xbox_limited"),
)

INFO_FEATURE_LINKS: tuple[tuple[str, str], ...] = (
    ("info_feature_link_nexus", "https://www.nexusmods.com/skyrimspecialedition/mods/203264?tab=description"),
    ("info_feature_link_github", "https://github.com/Mr-X88/Mod-Manager-Toolkit"),
)

INFO_RECOMMENDED_LINKS: tuple[tuple[str, str], ...] = (
    ("info_recommended_root_builder", "https://www.nexusmods.com/skyrimspecialedition/mods/31720?tab=files"),
    ("info_recommended_fomod_plus", "https://www.nexusmods.com/site/mods/2088?tab=files"),
)

def _load_language_files(folder: Path) -> dict[str, dict[str, Any]]:
    """Load language catalogs, normalize legacy structure, and report translation gaps."""
    languages: dict[str, dict[str, Any]] = {}
    if folder.is_dir():
        for path in sorted(folder.glob("*.json"), key=lambda item: item.name.casefold()):
            try:
                data = load_language_json(path)
                raw_translations = data.get("translations")
                if not isinstance(raw_translations, dict):
                    raise ValueError(f"{path.name}: translations must be a JSON object")
                translations = {str(key): str(value) for key, value in raw_translations.items()}
                code = path.stem.casefold()
                languages[code] = {
                    "name": str(data.get("language_name") or code),
                    "translations": translations,
                }
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
                logging.getLogger(__name__).warning("Skipping invalid language file %s: %s", path.name, exc)
                continue
    if "en" not in languages:
        languages["en"] = {"name": "English", "translations": {}}

    english = languages.get("en", {}).get("translations", {})
    active = discover_active_translation_keys(resource_root())
    english_keys = set(active["keys"]) & set(english) if active["keys"] else set(english)
    for code, payload in languages.items():
        current = payload.get("translations", {})
        missing = sorted(english_keys - set(current)) if code != "en" else []
        extra = sorted(set(current) - english_keys) if code != "en" else []
        reserved_placeholders = {
            key for key, value in current.items()
            if code != "en" and (
                LONG_TEXT_PLACEHOLDER_PATTERN.fullmatch(str(value))
                or UI_TEXT_PLACEHOLDER_PATTERN.fullmatch(str(value))
            )
        }
        untranslated = sorted(
            key for key in (english_keys & set(current))
            if code != "en" and key not in reserved_placeholders
            and key not in NON_TRANSLATABLE_PRODUCT_BRAND_KEYS
            and key not in NON_TRANSLATABLE_EXACT_KEYS_BY_LOCALE.get(code, set())
            and str(current.get(key)) == str(english.get(key))
        )
        placeholder_mismatches = sorted(
            key for key in (english_keys & set(current))
            if code != "en" and key not in reserved_placeholders
            and format_fields(current.get(key)) != format_fields(english.get(key))
        )
        payload["missing_keys"] = missing
        payload["extra_keys"] = extra
        payload["untranslated_keys"] = untranslated
        payload["placeholder_mismatches"] = placeholder_mismatches
        payload["reserved_placeholders"] = sorted(reserved_placeholders)
        # A text that still waits for its translation is shown in English, never as a token.
        for key in reserved_placeholders:
            if key in english:
                current[key] = english[key]
            else:
                del current[key]
        if missing or untranslated or placeholder_mismatches:
            logging.getLogger(__name__).warning(
                "Language %s is incomplete: missing=%d, unchanged-English=%d, placeholder-mismatches=%d",
                code, len(missing), len(untranslated), len(placeholder_mismatches),
            )
    return languages


class VortexTransferApp(tk.Tk):
    def _set_program_icon(self) -> None:
        icon = package_data("mmt.ico")
        if isinstance(icon, Path):
            self.iconbitmap(default=str(icon))
            return
        # Windows reads icons only from a file of their own.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "mmt.ico"
            path.write_bytes(icon.read_bytes())
            self.iconbitmap(default=str(path))

    def __init__(self) -> None:
        super().__init__()
        self.project_root = _project_root()
        self.language_dir = resource_root() / "languages"
        self.languages = _load_language_files(self.language_dir)
        self.language_code = "en"
        configure_localization(self.languages, self.language_code)
        self.language_display_to_code = {
            str(value["name"]): code for code, value in self.languages.items()
        }
        if "English" not in self.language_display_to_code:
            self.language_display_to_code["English"] = "en"

        self.title(f"{app_display_name()} v{APP_VERSION}")
        if os.name == "nt":
            self._set_program_icon()
        self._configure_responsive_window()

        self.messages: queue.Queue = queue.Queue()
        self.worker_running = False
        self._deferred_scan_logs: list[dict[str, Any]] = []
        self._deferred_scan_logs_lock = threading.Lock()
        self.cleanup_worker_running = False
        self.cleanup_plan: dict[str, Any] | None = None
        self.cleanup_preview_rows: dict[str, list[dict[str, Any]]] = {"keep": [], "delete": []}
        self.cleanup_preview_pages: dict[str, int] = {"keep": 0, "delete": 0}
        self.cleanup_preview_page_size = 300
        self.cleanup_preview_rendered_rows = 0
        self.cleanup_preview_render_total = 0
        self.cleanup_preview_rendering = False
        self.cleanup_game_map: dict[str, str] = {}
        self.cleanup_pending_signature: tuple[str, ...] | None = None
        self.cleanup_gamefolder_detect_running = False
        self.cleanup_gamefolder_detected_count: int | None = None
        self.cleanup_gamefolder_candidate_meta: dict[str, dict[str, str]] = {}
        self.cleanup_gamefolder_label_to_path: dict[str, str] = {}

        appdata = os.environ.get("APPDATA")
        default_user_data = str(Path(appdata) / "Vortex") if appdata else ""
        self.user_data_var = tk.StringVar(value=default_user_data)
        self.language_var = tk.StringVar(value="English")
        self.log_dir_var = tk.StringVar(value=str(self.project_root / "logs"))
        detected_mo2 = detect_mo2_instance()
        default_mo2_import = str(detected_mo2) if detected_mo2 else ""
        default_vortex_import = str(Path(appdata) / "Vortex") if appdata else ""
        # One in-memory Vortex --user-data selection is shared by every tab.
        # It is deliberately not persisted to disk for privacy reasons.
        self.shared_vortex_user_data_path = default_vortex_import
        self.shared_vortex_user_data_explicit = False
        self._syncing_vortex_paths = False
        self.collection_manager_paths = {"MO2": default_mo2_import, "Vortex": default_vortex_import}
        self.backup_manager_var = tk.StringVar(value="MO2")
        self.backup_manager_paths = {"MO2": default_mo2_import, "Vortex": default_vortex_import}
        self.backup_root_var = tk.StringVar(value=default_mo2_import)
        self.backup_output_dir_var = tk.StringVar(value=str(default_backup_directory()))
        self.backup_include_mod_files_var = tk.BooleanVar(value=False)
        self.backup_include_downloads_var = tk.BooleanVar(value=False)
        self.backup_selection_vars: dict[str, tk.BooleanVar] = {
            key: tk.BooleanVar(value=DEFAULT_SELECTION[key])
            for key in ("profile_membership", "save_games", "game_settings", "plugin_order")
        }
        self._backup_mo2_profile_membership_choice = True
        self.backup_selection_vars["mod_files"] = self.backup_include_mod_files_var
        self.backup_selection_vars["downloads"] = self.backup_include_downloads_var
        self.restore_mod_files_var = tk.BooleanVar(value=False)
        self.restore_downloads_var = tk.BooleanVar(value=False)
        self._backup_selection_checks: dict[str, ttk.Checkbutton] = {}
        self._backup_selection_groups: dict[str, ttk.LabelFrame] = {}
        self.backup_archive_var = tk.StringVar(value="")
        self.backup_payload_archive_var = tk.StringVar(value="")
        self.backup_preview_var = tk.StringVar(value=self._t("status_no_backup"))
        self._backup_default_status_text = self._t("status_ready")
        self.backup_status_var = tk.StringVar(value=self._backup_default_status_text)
        self.loaded_backup_manifest: dict[str, Any] | None = None
        self.loaded_backup_archive_path: Path | None = None
        self.backup_create_button: ttk.Button | None = None
        self.backup_restore_button: ttk.Button | None = None
        self.backup_load_button: ttk.Button | None = None
        self._labels: dict[str, Any] = {}

        self._build_ui()
        self._apply_language()
        self.after(120, self._drain_messages)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _configure_responsive_window(self) -> None:
        """Open at a useful fraction of the current screen and allow resizing."""
        self.update_idletasks()
        screen_width = max(640, int(self.winfo_screenwidth()))
        screen_height = max(520, int(self.winfo_screenheight()))
        width = min(1500, max(min(760, screen_width), int(screen_width * 0.84)))
        height = min(950, max(min(540, screen_height), int(screen_height * 0.84)))
        x = max(0, (screen_width - width) // 2)
        y = max(0, (screen_height - height) // 2)
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.minsize(min(760, width), min(540, height))
        self.resizable(True, True)


    def _t(self, key: str, **values: Any) -> str:
        fallback = self.languages.get("en", {}).get("translations", {})
        current = self.languages.get(self.language_code, {}).get("translations", {})
        template = current.get(key, fallback.get(key, key))
        try:
            return str(template).format(**values)
        except (KeyError, ValueError):
            return str(template)

    def _store_deferred_scan_logs(self, operation: str, entries: list[dict[str, Any]]) -> None:
        """Keep Scan Source details in memory until the next real operation."""
        prepared = []
        for entry in entries or []:
            if not isinstance(entry, dict):
                continue
            item = dict(entry)
            item["operation"] = str(item.get("operation") or operation or "source-scan")
            prepared.append(item)
        if not prepared:
            return
        with self._deferred_scan_logs_lock:
            self._deferred_scan_logs.extend(prepared)

    def _take_deferred_scan_logs(self) -> list[dict[str, Any]]:
        """Atomically hand buffered scans to the next operation's log run."""
        with self._deferred_scan_logs_lock:
            entries = self._deferred_scan_logs
            self._deferred_scan_logs = []
        return entries

    def _build_ui(self) -> None:
        outer = ttk.Frame(self, padding=8)
        outer.pack(fill="both", expand=True)

        top_bar = ttk.Frame(outer)
        top_bar.pack(fill="x", pady=(0, 8))
        self.version_label = ttk.Label(
            top_bar, text=f"v{APP_VERSION}", font=("Segoe UI", 9, "bold"),
        )
        self.version_label.pack(side="left", anchor="w", padx=(2, 0))
        self._labels["language"] = ttk.Label(top_bar)
        self._labels["language"].pack(side="right", padx=(8, 5))
        self.language_combo = ttk.Combobox(
            top_bar, textvariable=self.language_var, state="readonly", width=22,
            values=sorted(self.language_display_to_code),
        )
        self.language_combo.pack(side="right")
        self.language_combo.bind("<<ComboboxSelected>>", self._on_language_changed)

        self.main_notebook = ttk.Notebook(outer)
        self.main_notebook.pack(fill="both", expand=True)
        self.info_page = ttk.Frame(self.main_notebook, padding=7)
        self.transfer_page = ttk.Frame(self.main_notebook, padding=7)
        self.collection_page = ttk.Frame(self.main_notebook, padding=5)
        self.backup_page = ttk.Frame(self.main_notebook, padding=7)
        self.skyrim_page = ttk.Frame(self.main_notebook, padding=7)
        self.cleanup_page = ttk.Frame(self.main_notebook, padding=7)
        self.main_notebook.add(self.info_page, text=self._t("tab_information"))
        self.main_notebook.add(self.transfer_page, text=self._t("tab_profile_transfer"))
        self.main_notebook.add(self.collection_page, text=self._t("tab_collection_transfer"))
        self.main_notebook.add(self.backup_page, text=self._t("tab_backup_restore"))
        self.main_notebook.add(self.skyrim_page, text=self._t("tab_skyrim_versions"))
        self.main_notebook.add(self.cleanup_page, text=self._t("tab_cleanup"))

        self._build_information_tab()
        self.main_notebook.select(self.info_page)
        self._build_backup_tab()
        self._build_cleanup_tab()
        from .skyrim_version_gui import SkyrimVersionManagerPanel
        self.skyrim_version_panel = SkyrimVersionManagerPanel(self, self.skyrim_page)
        self.skyrim_version_panel.pack(fill="both", expand=True)

        from .transfer_gui import ProfileTransferDialog
        self.transfer_panel = ProfileTransferDialog(self, initial_direction="vortex_to_mo2")
        self.transfer_panel.pack(fill="both", expand=True)
        from .collection_gui import CollectionTransferPanel
        self.collection_panel = CollectionTransferPanel(self, self.collection_page)
        self.collection_panel.pack(fill="both", expand=True)
        self._bind_vortex_path_synchronization()

    def _build_information_tab(self) -> None:
        """Build the compact first-run overview with nested, searchable game coverage."""
        shell = ttk.Frame(self.info_page)
        shell.pack(fill="both", expand=True)
        canvas = tk.Canvas(shell, highlightthickness=0, borderwidth=0)
        scrollbar = ttk.Scrollbar(shell, orient="vertical", command=canvas.yview)
        content = ttk.Frame(canvas, padding=(8, 4, 8, 12))
        content.bind("<Configure>", lambda _event: canvas.configure(scrollregion=canvas.bbox("all")))
        window_id = canvas.create_window((0, 0), window=content, anchor="nw")
        canvas.configure(yscrollcommand=scrollbar.set)
        self.info_canvas_window_id = window_id
        canvas.bind("<Configure>", self._on_info_canvas_resize)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.info_canvas = canvas
        self.info_content = content

        self._info_labels: dict[str, ttk.Label] = {}
        title = ttk.Label(content, text=self._t("info_title"), font=("Segoe UI", 18, "bold"))
        title.pack(anchor="w", pady=(2, 5))
        intro = ttk.Label(content, text=self._t("info_intro"), justify="left", wraplength=1250)
        intro.pack(anchor="w", fill="x", pady=(0, 12))
        self._info_labels["title"] = title
        self._info_labels["intro"] = intro

        def section(key: str, heading_key: str, body_key: str) -> ttk.LabelFrame:
            frame = ttk.LabelFrame(content, text=self._t(heading_key), padding=9)
            frame.pack(fill="x", expand=True, pady=(0, 9))
            label = ttk.Label(frame, text=self._t(body_key), justify="left", wraplength=1220)
            label.pack(anchor="w", fill="x")
            self._info_labels[key] = label
            self._info_labels[f"{key}_title"] = frame
            return frame

        features_frame = section("features", "info_features_title", "info_features_body")
        feature_links_row = ttk.Frame(features_frame)
        feature_links_row.pack(anchor="w", fill="x", pady=(6, 0))
        self._info_link_labels: dict[str, ttk.Label] = {}
        for index, (text_key, url) in enumerate(INFO_FEATURE_LINKS):
            link = self._add_info_hyperlink(feature_links_row, text_key, url)
            if index:
                link.pack_configure(padx=(12, 0))
            self._info_link_labels[text_key] = link

        section("pages", "info_pages_title", "info_pages_body")

        games_frame = ttk.LabelFrame(content, text=self._t("info_games_title"), padding=9)
        games_frame.pack(fill="x", expand=True, pady=(0, 9))
        self._info_labels["games_title"] = games_frame
        self._info_labels["storefront"] = ttk.Label(
            games_frame, text=self._t("info_storefront_note"), justify="left", wraplength=1220
        )
        self._info_labels["storefront"].pack(anchor="w", fill="x", pady=(0, 7))

        # Put the filter directly above the independently scrollable list.
        filter_row = ttk.Frame(games_frame)
        filter_row.pack(fill="x", pady=(0, 4))
        self._info_labels["game_filter"] = ttk.Label(filter_row, text=self._t("info_game_filter_label"))
        self._info_labels["game_filter"].pack(side="left", padx=(0, 7))
        self.info_game_filter_var = tk.StringVar(value="")
        filter_entry = ttk.Entry(filter_row, textvariable=self.info_game_filter_var)
        filter_entry.pack(side="left", fill="x", expand=True)
        self.info_game_filter_entry = filter_entry
        filter_entry.bind("<KeyRelease>", self._filter_info_game_rows)
        self._info_labels["game_count"] = ttk.Label(filter_row, text="")
        self._info_labels["game_count"].pack(side="right", padx=(10, 0))

        list_frame = ttk.Frame(games_frame)
        list_frame.pack(fill="x", expand=True)
        # One compact row per game, in the order requested: game, DLC, stores, manager note.
        columns = ("game", "dlc", "store", "manager")
        self.info_games_tree = ttk.Treeview(list_frame, columns=columns, show="headings", height=11, selectmode="browse")
        self.info_games_heading_keys = {
            "game": "info_game_col_edition", "dlc": "info_game_col_dlc",
            "store": "info_game_col_storefront", "manager": "info_game_col_manager",
        }
        widths = {"game": 340, "dlc": 360, "store": 250, "manager": 430}
        for column, key in self.info_games_heading_keys.items():
            self.info_games_tree.heading(column, text=self._t(key))
            self.info_games_tree.column(column, width=widths[column], minwidth=120, stretch=True)
        y_scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.info_games_tree.yview)
        x_scroll = ttk.Scrollbar(list_frame, orient="horizontal", command=self.info_games_tree.xview)
        self.info_games_scrollbars = (y_scroll, x_scroll)
        self.info_games_tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        self.info_games_tree.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        list_frame.grid_rowconfigure(0, weight=1)
        list_frame.grid_columnconfigure(0, weight=1)
        self._info_game_rows = INFO_GAME_COVERAGE
        self._populate_info_game_rows()
        self.info_game_filter_var.trace_add("write", lambda *_args: self._filter_info_game_rows())

        recommended_frame = ttk.LabelFrame(
            games_frame, text=self._t("info_recommended_title"), padding=8
        )
        recommended_frame.pack(fill="x", expand=True, pady=(8, 0))
        self._info_labels["recommended_title"] = recommended_frame
        recommended_links_row = ttk.Frame(recommended_frame)
        recommended_links_row.pack(anchor="w", fill="x")
        for index, (text_key, url) in enumerate(INFO_RECOMMENDED_LINKS):
            link = self._add_info_hyperlink(recommended_links_row, text_key, url)
            if index:
                link.pack_configure(padx=(12, 0))
            self._info_link_labels[text_key] = link

        self._info_labels["dlc"] = ttk.Label(
            games_frame, text=self._t("info_dlc_note"), justify="left", wraplength=1220
        )
        self._info_labels["dlc"].pack(anchor="w", fill="x", pady=(7, 0))
        self._info_labels["scope"] = ttk.Label(
            content, text=self._t("info_support_note"), justify="left", wraplength=1250
        )
        self._info_labels["scope"].pack(anchor="w", fill="x", pady=(0, 4))

        # Scroll the whole Overview except when the pointer is over the nested table.
        self.bind_all("<MouseWheel>", self._on_info_mousewheel, add="+")
        self.bind_all("<Button-4>", self._on_info_mousewheel, add="+")
        self.bind_all("<Button-5>", self._on_info_mousewheel, add="+")

    def _add_info_hyperlink(self, parent: tk.Misc, text_key: str, url: str) -> ttk.Label:
        """Create a clearly styled, keyboard/mouse accessible external hyperlink."""
        label = ttk.Label(
            parent, text=self._t(text_key), foreground="#2468a0", cursor="hand2",
            font=("Segoe UI", 9, "underline"), takefocus=True,
        )
        label.pack(side="left")
        label.bind("<Button-1>", lambda _event, target=url: webbrowser.open_new_tab(target))
        label.bind("<Return>", lambda _event, target=url: webbrowser.open_new_tab(target))
        label.bind("<Enter>", lambda _event: label.configure(cursor="hand2"))
        return label

    def _on_info_canvas_resize(self, event: Any) -> None:
        """Keep Overview text inside the viewport while preserving vertical scrolling."""
        try:
            self.info_canvas.itemconfigure(self.info_canvas_window_id, width=max(1, int(event.width)))
            wrap = max(280, int(event.width) - 42)
            for key in ("intro", "features", "pages", "storefront", "dlc", "scope"):
                label = self._info_labels.get(key)
                if label is not None:
                    label.configure(wraplength=wrap)
        except (AttributeError, tk.TclError, TypeError, ValueError):
            return

    def _populate_info_game_rows(self) -> None:
        if getattr(self, "info_games_tree", None) is not None:
            self._filter_info_game_rows()

    def _filter_info_game_rows(self, _event: Any = None) -> None:
        tree = getattr(self, "info_games_tree", None)
        if tree is None:
            return
        query = str(self.info_game_filter_var.get() or "").strip().casefold()
        for item in tree.get_children(""):
            tree.delete(item)
        visible = 0
        for index, (game, dlc_key, stores, manager_key) in enumerate(self._info_game_rows):
            dlc = self._t(dlc_key)
            manager = self._t(manager_key)
            values = (game, dlc, stores, manager)
            if query and query not in " ".join(values).casefold():
                continue
            tree.insert("", "end", iid=f"info-game-{index:03d}", values=values)
            visible += 1
        count = self._info_labels.get("game_count")
        if count is not None:
            count.configure(text=self._t("info_game_results", visible=visible, total=len(self._info_game_rows)))

    def _on_info_mousewheel(self, event: Any) -> str | None:
        """Route wheel input to the game list or the complete Overview page."""
        try:
            if self.main_notebook.select() != str(self.info_page):
                return None
            node = self.winfo_containing(event.x_root, event.y_root)
            inner_list_widgets = (self.info_games_tree, *getattr(self, "info_games_scrollbars", ()))
            inside_tree = False
            while node is not None:
                if any(node == widget for widget in inner_list_widgets):
                    inside_tree = True
                    break
                parent_name = node.winfo_parent() if hasattr(node, "winfo_parent") else ""
                if not parent_name:
                    break
                node = node._nametowidget(parent_name)
            if getattr(event, "num", None) == 4:
                units = -3
            elif getattr(event, "num", None) == 5:
                units = 3
            else:
                delta = int(getattr(event, "delta", 0) or 0)
                units = -int(delta / 120) if abs(delta) >= 120 else (-1 if delta > 0 else 1)
            target = self.info_games_tree if inside_tree else self.info_canvas
            target.yview_scroll(units, "units")
            return "break"
        except (AttributeError, tk.TclError, KeyError):
            return None

    def _remember_vortex_user_data(self, raw_path: str | Path, *, origin: str = "") -> Path | None:
        """Normalize a Vortex root without coupling Profile Transfer endpoints.

        The application-wide Vortex root remains a shared default for active workflows. Profile Transfer is different: its source and destination may be
        two independent Vortex installations, so transfer_source may update
        only the source endpoint and transfer_target may update only the target.
        """
        if self._syncing_vortex_paths:
            return None
        raw = str(raw_path or "").strip().strip('"')
        if not raw:
            return None
        try:
            resolved = resolve_vortex_user_data_folder(Path(raw).expanduser())
            if not is_vortex_user_data_folder(resolved):
                return None
        except (OSError, RuntimeError, ValueError):
            return None
        value = str(resolved)
        old_value = str(getattr(self, "shared_vortex_user_data_path", "") or "")
        changed = bool(old_value and Path(old_value).expanduser().resolve() != resolved)
        self.shared_vortex_user_data_path = value
        self.shared_vortex_user_data_explicit = True
        self._syncing_vortex_paths = True
        try:
            self.backup_manager_paths["Vortex"] = value
            self.collection_manager_paths["Vortex"] = value
            if self.backup_manager_var.get() == "Vortex":
                self.backup_root_var.set(value)
            self.user_data_var.set(value)

            transfer = getattr(self, "transfer_panel", None)
            if transfer is not None:
                source_manager, target_manager = transfer._direction()

                # The two path maps are intentionally separate even when both
                # endpoints use the same manager type. Never mirror a path from
                # one side to the other (Vortex -> Vortex is a common case).
                if origin == "transfer_source" and source_manager == "Vortex":
                    previous_source = str(
                        transfer.source_manager_paths.get("Vortex", "") or ""
                    ).strip().strip('"')
                    try:
                        source_changed = (
                            not previous_source
                            or Path(previous_source).expanduser().resolve() != resolved
                        )
                    except (OSError, RuntimeError, ValueError):
                        source_changed = previous_source != value
                    transfer.source_manager_paths["Vortex"] = value
                    if transfer.source_path_var.get() != value:
                        transfer.source_path_var.set(value)
                    if source_changed:
                        # The loaded scan/snapshot belongs to the old source
                        # instance and must never be reused for the new folder.
                        transfer.source_scan = None
                        transfer.source_state = None
                        transfer.source_snapshot = None
                        transfer.source_profiles.clear()
                        transfer.source_games.clear()
                        try:
                            transfer.profile_combo.configure(values=[])
                            transfer.game_combo.configure(values=[])
                        except (AttributeError, tk.TclError):
                            pass

                elif origin == "transfer_target" and target_manager == "Vortex":
                    previous_target = str(
                        transfer.target_manager_paths.get("Vortex", "") or ""
                    ).strip().strip('"')
                    try:
                        target_changed = (
                            not previous_target
                            or Path(previous_target).expanduser().resolve() != resolved
                        )
                    except (OSError, RuntimeError, ValueError):
                        target_changed = previous_target != value
                    transfer.target_manager_paths["Vortex"] = value
                    if transfer.target_path_var.get() != value:
                        transfer.target_path_var.set(value)
                    if target_changed:
                        transfer._target_folder_resolution = None

                # Backup and Collection changes update the shared default but
                # never overwrite independently selected transfer endpoints.

            collection = getattr(self, "collection_panel", None)
            if collection is not None:
                collection.target_vortex_user_data_var.set(value)
                # A source path is a Vortex root only in this mode; leave MVTB
                # and standalone JSON file selections untouched.
                source_is_folder = False
                current_source = collection.source_path_var.get().strip().strip('"')
                if current_source:
                    try:
                        source_is_folder = Path(current_source).expanduser().is_dir()
                    except OSError:
                        source_is_folder = False
                if origin == "collection_source" or not current_source or source_is_folder:
                    if changed and collection.source_root is not None:
                        collection.source_state = None
                        collection.source_root = None
                        collection.source_kind = ""
                        collection.collection_options.clear()
                        collection.game_options.clear()
                        collection.profile_options.clear()
                        try:
                            collection.source_game_combo.configure(values=[])
                            collection.source_collection_combo.configure(values=[])
                            collection.source_profile_combo.configure(values=[])
                        except (AttributeError, tk.TclError):
                            pass
                    collection.source_path_var.set(value)
        finally:
            self._syncing_vortex_paths = False
        return resolved

    def _bind_vortex_path_synchronization(self) -> None:
        """Keep the shared root current when users type paths in any tab."""
        def bind(variable: Any, predicate: Any, origin: str) -> None:
            variable.trace_add(
                "write",
                lambda *_args, var=variable, check=predicate, tag=origin: (
                    self._remember_vortex_user_data(var.get(), origin=tag)
                    if not self._syncing_vortex_paths and check() else None
                ),
            )

        bind(self.backup_root_var, lambda: self.backup_manager_var.get() == "Vortex", "backup")
        transfer = self.transfer_panel
        bind(transfer.source_path_var, lambda: transfer._direction()[0] == "Vortex", "transfer_source")
        bind(transfer.target_path_var, lambda: transfer._direction()[1] == "Vortex", "transfer_target")
        collection = self.collection_panel
        bind(collection.source_path_var, lambda: Path(collection.source_path_var.get().strip().strip('"')).is_dir(), "collection_source")
        bind(collection.target_vortex_user_data_var, lambda: True, "collection_target")

    def _build_backup_tab(self) -> None:
        self.backup_canvas = tk.Canvas(self.backup_page, highlightthickness=0, borderwidth=0)
        backup_scrollbar = ttk.Scrollbar(self.backup_page, orient="vertical", command=self.backup_canvas.yview)
        self.backup_canvas.configure(yscrollcommand=backup_scrollbar.set)
        self.backup_canvas.pack(side="left", fill="both", expand=True)
        backup_scrollbar.pack(side="right", fill="y")
        self.backup_content = ttk.Frame(self.backup_canvas, padding=4)
        self._backup_canvas_window = self.backup_canvas.create_window((0, 0), window=self.backup_content, anchor="nw")
        self.backup_content.bind("<Configure>", lambda _event: self.backup_canvas.configure(scrollregion=self.backup_canvas.bbox("all")))
        self.backup_canvas.bind("<Configure>", self._resize_backup_canvas)
        self.backup_canvas.bind_all("<MouseWheel>", self._on_backup_mousewheel, add="+")
        intro = ttk.Label(self.backup_content, text=self._t("backup_intro"), wraplength=1080, justify="left")
        intro.pack(fill="x", anchor="w", pady=(0, 7))
        self._backup_widgets: dict[str, Any] = {"intro": intro}

        create_group = ttk.LabelFrame(self.backup_content, text=self._t("backup_create_group"), padding=7)
        create_group.pack(fill="x", pady=(0, 7))
        self._backup_widgets["create_group"] = create_group
        labels = [
            ("manager_label", "backup_manager"), ("root_label", "backup_root"),
            ("output_label", "backup_output_dir"),
        ]
        for row, (widget_key, translation_key) in enumerate(labels):
            label = ttk.Label(create_group, text=self._t(translation_key))
            label.grid(row=row, column=0, sticky="w", pady=4)
            self._backup_widgets[widget_key] = label
        self.backup_manager_combo = ttk.Combobox(
            create_group, textvariable=self.backup_manager_var, values=("MO2", "Vortex"),
            state="readonly", width=20,
        )
        self.backup_manager_combo.grid(row=0, column=1, sticky="w", padx=8, pady=4)
        self.backup_manager_combo.bind("<<ComboboxSelected>>", self._on_backup_manager_changed)
        ttk.Entry(create_group, textvariable=self.backup_root_var).grid(row=1, column=1, sticky="ew", padx=8, pady=4)
        self._backup_widgets["browse_root"] = ttk.Button(create_group, command=self._browse_backup_root)
        self._backup_widgets["browse_root"].grid(row=1, column=2, sticky="ew", pady=4)
        ttk.Entry(create_group, textvariable=self.backup_output_dir_var).grid(row=2, column=1, sticky="ew", padx=8, pady=4)
        self._backup_widgets["browse_output"] = ttk.Button(create_group, command=self._browse_backup_output)
        self._backup_widgets["browse_output"].grid(row=2, column=2, sticky="ew", pady=4)
        backup_selection = ttk.LabelFrame(create_group, text=self._t("backup_selection_group"), padding=6)
        backup_selection.grid(row=3, column=0, columnspan=3, sticky="ew", padx=2, pady=(6, 2))
        self._backup_widgets["selection_group"] = backup_selection
        for index, key in enumerate(("profile_membership", "save_games", "game_settings", "plugin_order", "mod_files", "downloads")):
            check = ttk.Checkbutton(
                backup_selection,
                text=(self._t("backup_include_mod_files") if key == "mod_files" else
                      self._t("backup_include_downloads") if key == "downloads" else self._t(f"check_{key}")),
                variable=self.backup_selection_vars[key],
            )
            check.grid(row=index // 3, column=index % 3, sticky="w", padx=7, pady=3)
            self._backup_selection_checks[key] = check
            if key == "mod_files":
                self.backup_include_mod_files_check = check
        mod_files_notice = ttk.Label(
            create_group, text=self._t("local_mod_files_legal_notice"),
            wraplength=1050, justify="left", foreground="#555555",
        )
        mod_files_notice.grid(row=4, column=0, columnspan=3, sticky="w", padx=5, pady=(4, 2))
        self._backup_widgets["local_mod_files_legal_notice"] = mod_files_notice
        core_note = ttk.Label(
            create_group, text=self._t("backup_core_note"),
            wraplength=1050, justify="left", foreground="#555555",
        )
        core_note.grid(row=5, column=0, columnspan=3, sticky="w", padx=5, pady=(4, 2))
        self._backup_widgets["core_note"] = core_note
        self.backup_create_button = ttk.Button(create_group, command=self._start_manager_backup)
        self.backup_create_button.grid(row=6, column=1, sticky="w", padx=8, pady=(8, 2))
        self.backup_create_progress = ProgressDisplay(create_group, textvariable=self.backup_status_var)
        self.backup_create_progress.grid(row=6, column=2, sticky="ew", padx=8, pady=(8, 2))
        self.backup_create_progress.set_idle()
        create_group.columnconfigure(1, weight=1)
        create_group.columnconfigure(2, weight=1)

        restore_group = ttk.LabelFrame(self.backup_content, text=self._t("backup_restore_group"), padding=7)
        restore_group.pack(fill="x", pady=(0, 7))
        self._backup_widgets["restore_group"] = restore_group
        self._backup_widgets["archive_label"] = ttk.Label(restore_group, text=self._t("backup_file"))
        self._backup_widgets["archive_label"].grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(restore_group, textvariable=self.backup_archive_var).grid(row=0, column=1, sticky="ew", padx=8, pady=4)
        self._backup_widgets["browse_archive"] = ttk.Button(restore_group, command=self._browse_backup_archive)
        self._backup_widgets["browse_archive"].grid(row=0, column=2, sticky="ew", pady=4)

        self._backup_widgets["payload_archive_label"] = ttk.Label(
            restore_group, text=self._t("backup_payload_file"),
        )
        self._backup_widgets["payload_archive_label"].grid(row=1, column=0, sticky="w", pady=4)
        self.backup_payload_archive_entry = ttk.Entry(
            restore_group, textvariable=self.backup_payload_archive_var,
        )
        self.backup_payload_archive_entry.grid(row=1, column=1, sticky="ew", padx=8, pady=4)
        self.backup_payload_browse_button = ttk.Button(
            restore_group, command=self._browse_backup_payload_archive,
        )
        self.backup_payload_browse_button.grid(row=1, column=2, sticky="ew", pady=4)
        self._backup_widgets["payload_archive_help"] = ttk.Label(
            restore_group, text=self._t("backup_payload_file_help"), wraplength=1050,
            justify="left", foreground="#555555",
        )
        self._backup_widgets["payload_archive_help"].grid(
            row=2, column=0, columnspan=3, sticky="w", padx=5, pady=(0, 5),
        )

        self.backup_load_button = ttk.Button(restore_group, command=self._load_backup_archive)
        self.backup_load_button.grid(row=3, column=1, sticky="w", padx=8, pady=(4, 8))
        self._backup_widgets["load_archive"] = self.backup_load_button
        payload_restore = ttk.LabelFrame(restore_group, text=self._t("backup_restore_payload_group"), padding=5)
        payload_restore.grid(row=4, column=0, columnspan=3, sticky="ew", padx=2, pady=(0, 6))
        self._backup_widgets["restore_payload_group"] = payload_restore
        self.restore_mod_files_check = ttk.Checkbutton(
            payload_restore, text=self._t("backup_restore_mod_files"), variable=self.restore_mod_files_var,
        )
        self.restore_mod_files_check.grid(row=0, column=0, sticky="w", padx=6, pady=2)
        self.restore_downloads_check = ttk.Checkbutton(
            payload_restore, text=self._t("backup_restore_downloads"), variable=self.restore_downloads_var,
        )
        self.restore_downloads_check.grid(row=0, column=1, sticky="w", padx=6, pady=2)
        restore_notice = ttk.Label(
            payload_restore, text=self._t("local_mod_files_legal_notice"),
            wraplength=1000, justify="left", foreground="#555555",
        )
        restore_notice.grid(row=1, column=0, columnspan=3, sticky="w", padx=6, pady=(4, 2))
        self._backup_widgets["local_mod_files_legal_notice_restore"] = restore_notice
        preview = ttk.Label(restore_group, textvariable=self.backup_preview_var, wraplength=1060, justify="left")
        preview.grid(row=5, column=0, columnspan=3, sticky="w", pady=(2, 8))
        self._backup_widgets["preview"] = preview
        self.backup_restore_button = ttk.Button(restore_group, command=self._start_manager_restore, state="disabled")
        self.backup_restore_button.grid(row=6, column=1, sticky="w", padx=8, pady=4)
        self.backup_restore_progress = ProgressDisplay(restore_group, textvariable=self.backup_status_var)
        self.backup_restore_progress.grid(row=6, column=2, sticky="ew", padx=8, pady=4)
        self.backup_restore_progress.set_idle()
        restore_group.columnconfigure(1, weight=1)
        restore_group.columnconfigure(2, weight=1)

        status = ttk.Label(self.backup_content, textvariable=self.backup_status_var, wraplength=1080)
        status.pack(fill="x", anchor="w", pady=(4, 0))
        self._backup_widgets["status"] = status
        backup_logs = ttk.LabelFrame(self.backup_content, text=self._t("logs_group"), padding=8)
        self.backup_logs_frame = backup_logs
        backup_logs.pack(fill="both", expand=True, pady=(8, 0))
        self.backup_log_text = tk.Text(backup_logs, height=28, wrap="word", state="disabled", font=("Consolas", 9))
        backup_log_scroll = ttk.Scrollbar(backup_logs, orient="vertical", command=self.backup_log_text.yview)
        self.backup_log_text.configure(yscrollcommand=backup_log_scroll.set)
        self.backup_log_text.pack(side="left", fill="both", expand=True)
        backup_log_scroll.pack(side="right", fill="y")
        self.backup_log_text.tag_configure("ERROR", foreground="#b00020")
        self.backup_log_text.tag_configure("WARNING", foreground="#9a6500")
        self.backup_log_text.tag_configure(USER_NOTIFICATION_NAME, foreground="#0b5cad")

    def _build_cleanup_tab(self) -> None:
        from .cleanup import ensure_gamefolder_rule_file

        self.cleanup_rules_file = ensure_gamefolder_rule_file(self.project_root)
        self.cleanup_canvas = tk.Canvas(self.cleanup_page, highlightthickness=0, borderwidth=0)
        cleanup_scrollbar = ttk.Scrollbar(self.cleanup_page, orient="vertical", command=self.cleanup_canvas.yview)
        self.cleanup_canvas.configure(yscrollcommand=cleanup_scrollbar.set)
        self.cleanup_canvas.pack(side="left", fill="both", expand=True)
        cleanup_scrollbar.pack(side="right", fill="y")
        self.cleanup_content = ttk.Frame(self.cleanup_canvas, padding=4)
        self._cleanup_canvas_window = self.cleanup_canvas.create_window((0, 0), window=self.cleanup_content, anchor="nw")
        self.cleanup_content.bind("<Configure>", lambda _event: self.cleanup_canvas.configure(scrollregion=self.cleanup_canvas.bbox("all")))
        self.cleanup_canvas.bind("<Configure>", lambda event: self.cleanup_canvas.itemconfigure(self._cleanup_canvas_window, width=event.width))
        self.cleanup_canvas.bind_all("<MouseWheel>", self._on_cleanup_mousewheel, add="+")
        self.cleanup_canvas.bind_all("<Button-4>", self._on_cleanup_mousewheel, add="+")
        self.cleanup_canvas.bind_all("<Button-5>", self._on_cleanup_mousewheel, add="+")
        self.cleanup_manager_var = tk.StringVar(value="MO2")
        self.cleanup_vortex_instance_var = tk.StringVar(value="1")
        default_mo2 = str(self.backup_manager_paths.get("MO2") or "")
        self.cleanup_root_var = tk.StringVar(value=default_mo2)
        self.cleanup_game_var = tk.StringVar(value="")
        self.cleanup_game_folder_var = tk.StringVar(value="")
        self._cleanup_default_status_text = self._t("cleanup_idle")
        self.cleanup_status_var = tk.StringVar(value=self._cleanup_default_status_text)
        self.cleanup_progress_var = tk.StringVar(value="")
        self.cleanup_gamefolder_var = tk.BooleanVar(value=False)
        self.cleanup_mode_vars: dict[str, tk.BooleanVar] = {
            key: tk.BooleanVar(value=False)
            for key in ("disabled", "all", "not_installed")
        }
        # Game-category removal is a separate operation for both managers.
        self.cleanup_game_category_var = tk.BooleanVar(value=False)
        self.cleanup_category_and_folder_var = tk.BooleanVar(value=False)
        self._cleanup_widgets: dict[str, Any] = {}

        header = ttk.Label(self.cleanup_content, text=self._t("cleanup_intro"), wraplength=1120, justify="left")
        header.pack(fill="x", anchor="w", pady=(0, 8))
        self._cleanup_widgets["intro"] = header

        options = ttk.LabelFrame(self.cleanup_content, text=self._t("cleanup_options_group"), padding=8)
        options.pack(fill="x", pady=(0, 7))
        self._cleanup_widgets["options_group"] = options
        warning = ttk.Label(options, text=self._t("cleanup_warning"), foreground="#9a6500", wraplength=1120, justify="left")
        warning.grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 8))
        self._cleanup_widgets["warning"] = warning

        # Keep mod-manager cleanup and standalone game-folder cleanup in two
        # distinct, labelled groups. This makes their different targets and
        # prerequisites obvious without changing the cleanup behavior.
        manager_group = ttk.LabelFrame(
            options, text=self._t("cleanup_modmanager_group"), padding=8,
        )
        manager_group.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        self._cleanup_widgets["manager_group"] = manager_group
        # Every option has a short description of what it removes and what stays.
        self._cleanup_widgets["mode_disabled"] = ttk.Checkbutton(
            manager_group, text=self._t("cleanup_disabled_option"), variable=self.cleanup_mode_vars["disabled"],
            command=lambda: self._on_cleanup_mode_changed("disabled"),
        )
        self._cleanup_widgets["mode_all"] = ttk.Checkbutton(
            manager_group, text=self._t("cleanup_all_option"), variable=self.cleanup_mode_vars["all"],
            command=lambda: self._on_cleanup_mode_changed("all"),
        )
        self._cleanup_widgets["mode_not_installed"] = ttk.Checkbutton(
            manager_group, text=self._t("cleanup_not_installed_option"), variable=self.cleanup_mode_vars["not_installed"],
            command=lambda: self._on_cleanup_mode_changed("not_installed"),
        )
        self._cleanup_widgets["game_category"] = ttk.Checkbutton(
            manager_group, text=self._t("cleanup_game_category_option"), variable=self.cleanup_game_category_var,
            command=self._on_cleanup_game_category_changed,
        )
        self._cleanup_widgets["category_and_folder"] = ttk.Checkbutton(
            manager_group, text=self._t("cleanup_category_and_folder_option"), variable=self.cleanup_category_and_folder_var,
            command=self._on_cleanup_category_and_folder_changed,
        )
        for index, (key, text_key) in enumerate(CLEANUP_OPTION_DESCRIPTIONS.items()):
            self._cleanup_widgets[key].grid(row=2 * index, column=0, sticky="w", pady=(2, 0))
            description = ttk.Label(manager_group, text=self._t(text_key), wraplength=1060, justify="left")
            description.grid(row=2 * index + 1, column=0, sticky="w", padx=(22, 0), pady=(0, 6))
            self._cleanup_widgets[f"{key}_description"] = description
        # The manager/game selectors belong to the Modmanager cleanup choices,
        # and are revealed only after one of the manager operations is selected.
        source = ttk.LabelFrame(manager_group, text=self._t("cleanup_source_group"), padding=8)
        source.grid(row=2 * len(CLEANUP_OPTION_DESCRIPTIONS), column=0, columnspan=4, sticky="ew", pady=(8, 0))
        self._cleanup_widgets["source_group"] = source
        self._cleanup_widgets["manager_label"] = ttk.Label(source, text=self._t("cleanup_manager"))
        self._cleanup_widgets["manager_label"].grid(row=0, column=0, sticky="w", pady=3)
        self.cleanup_manager_combo = ttk.Combobox(source, textvariable=self.cleanup_manager_var,
                                                  values=("MO2", "Vortex"), state="readonly", width=16)
        self.cleanup_manager_combo.grid(row=0, column=1, sticky="w", padx=7, pady=3)
        self.cleanup_manager_combo.bind("<<ComboboxSelected>>", self._on_cleanup_manager_changed)
        self._cleanup_widgets["manager_combo"] = self.cleanup_manager_combo
        self._cleanup_widgets["vortex_instance_label"] = ttk.Label(source, text=self._t("cleanup_vortex_instance"))
        self._cleanup_widgets["vortex_instance_label"].grid(row=1, column=0, sticky="w", pady=3)
        self.cleanup_vortex_instance_combo = ttk.Combobox(
            source, textvariable=self.cleanup_vortex_instance_var,
            values=tuple(str(number) for number in range(1, 11)),
            state="disabled", width=8,
        )
        self.cleanup_vortex_instance_combo.grid(row=1, column=1, sticky="w", padx=7, pady=3)
        self.cleanup_vortex_instance_combo.bind(
            "<<ComboboxSelected>>", self._on_cleanup_vortex_instance_changed
        )
        self._cleanup_widgets["vortex_instance_combo"] = self.cleanup_vortex_instance_combo
        self._cleanup_widgets["root_label"] = ttk.Label(source, text=self._t("cleanup_root"))
        self._cleanup_widgets["root_label"].grid(row=2, column=0, sticky="w", pady=3)
        root_entry = ttk.Entry(source, textvariable=self.cleanup_root_var)
        root_entry.grid(row=2, column=1, sticky="ew", padx=7, pady=3)
        root_entry.bind("<KeyRelease>", lambda _event: self._clear_cleanup_preview())
        self._cleanup_widgets["browse_root"] = ttk.Button(source, text=self._t("browse"), command=self._browse_cleanup_root)
        self._cleanup_widgets["browse_root"].grid(row=2, column=2, sticky="ew", pady=3)
        self._cleanup_widgets["game_label"] = ttk.Label(source, text=self._t("cleanup_game"))
        self._cleanup_widgets["game_label"].grid(row=3, column=0, sticky="w", pady=3)
        self.cleanup_game_combo = ttk.Combobox(source, textvariable=self.cleanup_game_var, state="readonly", width=48)
        self.cleanup_game_combo.grid(row=3, column=1, sticky="w", padx=7, pady=3)
        self.cleanup_game_combo.bind("<<ComboboxSelected>>", lambda _event: self._clear_cleanup_preview())
        self._cleanup_widgets["load_games"] = ttk.Button(source, text=self._t("cleanup_load_games"), command=self._load_cleanup_games)
        self._cleanup_widgets["load_games"].grid(row=3, column=2, sticky="ew", pady=3)
        # "Delete not installed mods" compares all instances with the same download folder.
        self._cleanup_widgets["add_instance_note"] = ttk.Label(
            source, text=self._t("cleanup_add_instance_note"), wraplength=820, justify="left")
        self._cleanup_widgets["add_instance_note"].grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 3))
        self._cleanup_widgets["add_instance"] = ttk.Button(
            source, text=self._t("cleanup_add_instance"), command=self._add_cleanup_instance)
        self._cleanup_widgets["add_instance"].grid(row=4, column=2, sticky="ew", pady=(6, 3))
        source.columnconfigure(1, weight=1)
        self.cleanup_manager_var.trace_add("write", self._show_cleanup_vortex_instance)
        self._show_cleanup_vortex_instance()
        manager_group.columnconfigure(0, weight=1)

        separator = ttk.Separator(options, orient="horizontal")
        separator.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        self._cleanup_widgets["sections_separator"] = separator

        gamefolder_group = ttk.LabelFrame(
            options, text=self._t("cleanup_gamefolder_group"), padding=8,
        )
        gamefolder_group.grid(row=3, column=0, columnspan=4, sticky="ew")
        self._cleanup_widgets["gamefolder_group"] = gamefolder_group
        gamefolder = ttk.Checkbutton(gamefolder_group, text=self._t("cleanup_gamefolder_option"),
                                     variable=self.cleanup_gamefolder_var,
                                     command=self._on_cleanup_gamefolder_changed)
        gamefolder.grid(row=0, column=0, columnspan=4, sticky="w", pady=2)
        self._cleanup_widgets["gamefolder_check"] = gamefolder
        self._cleanup_widgets["gamefolder_description"] = ttk.Label(
            gamefolder_group, text=self._t("cleanup_gamefolder_description"), wraplength=1080, justify="left"
        )
        self._cleanup_widgets["gamefolder_description"].grid(row=1, column=0, columnspan=4, sticky="w", pady=(2, 6))
        self._cleanup_widgets["gamefolder_path_label"] = ttk.Label(gamefolder_group, text=self._t("cleanup_gamefolder_path"))
        self._cleanup_widgets["gamefolder_path_label"].grid(row=2, column=0, sticky="w", pady=2)
        gamefolder_entry = ttk.Combobox(gamefolder_group, textvariable=self.cleanup_game_folder_var, state="normal", width=48)
        gamefolder_entry.grid(row=2, column=1, sticky="ew", padx=7, pady=2)
        gamefolder_entry.bind("<KeyRelease>", lambda _event: self._clear_cleanup_preview())
        gamefolder_entry.bind("<<ComboboxSelected>>", self._on_cleanup_gamefolder_path_selected)
        self._cleanup_widgets["gamefolder_entry"] = gamefolder_entry
        self._cleanup_widgets["browse_gamefolder"] = ttk.Button(gamefolder_group, text=self._t("browse"), command=self._browse_cleanup_gamefolder)
        self._cleanup_widgets["browse_gamefolder"].grid(row=2, column=2, sticky="ew", pady=2)
        self._cleanup_widgets["detect_gamefolder"] = ttk.Button(
            gamefolder_group, text=self._t("cleanup_detect_gamefolder"), command=self._start_cleanup_gamefolder_detection
        )
        self._cleanup_widgets["detect_gamefolder"].grid(row=2, column=3, sticky="ew", padx=(6, 0), pady=2)
        self._cleanup_widgets["gamefolder_detection_note"] = ttk.Label(
            gamefolder_group, text=self._t("cleanup_gamefolder_autodetect"), wraplength=900, justify="left"
        )
        self._cleanup_widgets["gamefolder_detection_note"].grid(row=3, column=0, columnspan=2, sticky="w", pady=2)
        self._cleanup_widgets["open_rules"] = ttk.Button(gamefolder_group, text=self._t("cleanup_open_rules"), command=self._open_cleanup_rules)
        self._cleanup_widgets["open_rules"].grid(row=3, column=2, sticky="ew", pady=2)
        self.cleanup_gamefolder_detection_status_var = tk.StringVar(value=self._t("cleanup_detect_gamefolder_hint"))
        self._cleanup_widgets["gamefolder_detection_status"] = ttk.Label(
            gamefolder_group, textvariable=self.cleanup_gamefolder_detection_status_var, wraplength=430, justify="left"
        )
        self._cleanup_widgets["gamefolder_detection_status"].grid(row=3, column=3, sticky="w", padx=(6, 0), pady=2)
        gamefolder_group.columnconfigure(1, weight=1)
        options.columnconfigure(0, weight=1)

        preview_actions = ttk.Frame(self.cleanup_content)
        preview_actions.pack(fill="x", pady=(0, 6))
        self.cleanup_preview_button = ttk.Button(preview_actions, text=self._t("cleanup_preview"), command=self._start_cleanup_preview)
        self.cleanup_preview_button.pack(side="left")
        self.cleanup_apply_button = ttk.Button(preview_actions, text=self._t("cleanup_delete"), command=self._confirm_cleanup, state="disabled")
        self.cleanup_apply_button.pack(side="left", padx=7)
        ttk.Label(preview_actions, textvariable=self.cleanup_status_var, wraplength=700).pack(side="left", padx=10, fill="x", expand=True)

        progress_row = ttk.Frame(self.cleanup_content)
        progress_row.pack(fill="x", pady=(0, 7))
        self.cleanup_progress = ttk.Progressbar(progress_row, orient="horizontal", mode="determinate",
                                                maximum=100, length=250)
        self.cleanup_progress.pack(side="left", padx=(0, 8))
        self.cleanup_progress_label = ttk.Label(progress_row, textvariable=self.cleanup_progress_var,
                                                wraplength=900, justify="left")
        self.cleanup_progress_label.pack(side="left", fill="x", expand=True)

        lists = ttk.Frame(self.cleanup_content)
        lists.pack(fill="both", expand=True)
        self.cleanup_keep_group = ttk.LabelFrame(lists, text=self._t("cleanup_keep_group"), padding=5)
        self.cleanup_keep_group.pack(side="left", fill="both", expand=True, padx=(0, 5))
        self.cleanup_delete_group = ttk.LabelFrame(lists, text=self._t("cleanup_delete_group"), padding=5)
        self.cleanup_delete_group.pack(side="left", fill="both", expand=True, padx=(5, 0))
        columns = ("name", "version", "archive", "profiles")
        self.cleanup_keep_page_var = tk.StringVar(value="")
        self.cleanup_delete_page_var = tk.StringVar(value="")
        cleanup_trees: dict[str, ttk.Treeview] = {}
        for key, group, page_var in (
            ("keep", self.cleanup_keep_group, self.cleanup_keep_page_var),
            ("delete", self.cleanup_delete_group, self.cleanup_delete_page_var),
        ):
            table_frame = ttk.Frame(group)
            table_frame.pack(fill="both", expand=True)
            tree = ttk.Treeview(table_frame, columns=columns, show="headings", height=24)
            cleanup_trees[key] = tree
            for col, label_key, width in (("name", "cleanup_column_name", 230), ("version", "cleanup_column_version", 90),
                                          ("archive", "cleanup_column_archive", 170), ("profiles", "cleanup_column_profiles", 150)):
                label = self._t(label_key)
                tree.heading(col, text=label)
                tree.column(col, width=width, minwidth=70, stretch=col in {"name", "archive"})
            scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=tree.yview)
            tree.configure(yscrollcommand=scrollbar.set)
            tree.pack(side="left", fill="both", expand=True)
            scrollbar.pack(side="right", fill="y")
            pager = ttk.Frame(group)
            pager.pack(fill="x", pady=(4, 0))
            previous = ttk.Button(pager, text=self._t("cleanup_page_previous"), width=10,
                                   command=lambda k=key: self._change_cleanup_page(k, -1), state="disabled")
            previous.pack(side="left")
            next_page = ttk.Button(pager, text=self._t("cleanup_page_next"), width=10,
                                    command=lambda k=key: self._change_cleanup_page(k, 1), state="disabled")
            next_page.pack(side="left", padx=(5, 8))
            ttk.Label(pager, textvariable=page_var).pack(side="left", fill="x", expand=True)
            self._cleanup_widgets[f"{key}_previous_page"] = previous
            self._cleanup_widgets[f"{key}_next_page"] = next_page
        self.cleanup_keep_tree = cleanup_trees["keep"]
        self.cleanup_delete_tree = cleanup_trees["delete"]
        self._cleanup_widgets["keep_tree"] = self.cleanup_keep_tree
        self._cleanup_widgets["delete_tree"] = self.cleanup_delete_tree
        cleanup_logs = ttk.LabelFrame(self.cleanup_content, text=self._t("logs_group"), padding=8)
        self.cleanup_logs_frame = cleanup_logs
        cleanup_logs.pack(fill="both", expand=True, pady=(8, 0))
        self.cleanup_log_text = tk.Text(cleanup_logs, height=28, wrap="word", state="disabled", font=("Consolas", 9))
        cleanup_log_scroll = ttk.Scrollbar(cleanup_logs, orient="vertical", command=self.cleanup_log_text.yview)
        self.cleanup_log_text.configure(yscrollcommand=cleanup_log_scroll.set)
        self.cleanup_log_text.pack(side="left", fill="both", expand=True)
        cleanup_log_scroll.pack(side="right", fill="y")
        self.cleanup_log_text.tag_configure("ERROR", foreground="#b00020")
        self.cleanup_log_text.tag_configure("WARNING", foreground="#9a6500")
        self.cleanup_log_text.tag_configure(USER_NOTIFICATION_NAME, foreground="#0b5cad")
        self._update_cleanup_option_visibility()
        # Populate the standalone game-folder field from the actual installed
        # game metadata without blocking GUI startup.

    def _apply_cleanup_language(self) -> None:
        widgets = getattr(self, "_cleanup_widgets", {})
        if hasattr(self, "cleanup_status_var"):
            self._cleanup_default_status_text = refresh_status_if_default(
                self.cleanup_status_var, getattr(self, "_cleanup_default_status_text", ""),
                self._t("cleanup_idle"),
            )
        cleanup_logs_frame = getattr(self, "cleanup_logs_frame", None)
        if cleanup_logs_frame is not None:
            try:
                cleanup_logs_frame.configure(text=self._t("logs_group"))
            except tk.TclError:
                pass
        mapping = {
            "intro": "cleanup_intro", "source_group": "cleanup_source_group",
            "options_group": "cleanup_options_group", "warning": "cleanup_warning",
            "manager_group": "cleanup_modmanager_group", "gamefolder_group": "cleanup_gamefolder_group",
            "browse_root": "browse", "load_games": "cleanup_load_games",
            "gamefolder_check": "cleanup_gamefolder_option",
            "gamefolder_description": "cleanup_gamefolder_description",
            "browse_gamefolder": "browse", "open_rules": "cleanup_open_rules",
            "detect_gamefolder": "cleanup_detect_gamefolder",
            "gamefolder_detection_note": "cleanup_gamefolder_autodetect",
            "mode_disabled": "cleanup_disabled_option", "mode_all": "cleanup_all_option",
            "mode_not_installed": "cleanup_not_installed_option",
            "add_instance_note": "cleanup_add_instance_note", "add_instance": "cleanup_add_instance",
            **{f"{key}_description": text_key for key, text_key in CLEANUP_OPTION_DESCRIPTIONS.items()},
            "game_category": "cleanup_game_category_option",
            "category_and_folder": "cleanup_category_and_folder_option",
            "manager_label": "cleanup_manager", "vortex_instance_label": "cleanup_vortex_instance",
            "root_label": "cleanup_root", "game_label": "cleanup_game",
            "gamefolder_path_label": "cleanup_gamefolder_path",
        }
        for key, translation in mapping.items():
            widget = widgets.get(key)
            if widget is not None:
                try:
                    widget.configure(text=self._t(translation))
                except tk.TclError:
                    pass
        if hasattr(self, "cleanup_preview_button"):
            self.cleanup_preview_button.configure(text=self._t("cleanup_preview"))
            self.cleanup_apply_button.configure(text=self._t("cleanup_delete"))
        if hasattr(self, "cleanup_gamefolder_detection_status_var") and not self.cleanup_gamefolder_detect_running:
            self.cleanup_gamefolder_detection_status_var.set(self._cleanup_gamefolder_detection_status())
        if hasattr(self, "cleanup_keep_group"):
            self.cleanup_keep_group.configure(text=self._t("cleanup_keep_group"))
            self.cleanup_delete_group.configure(text=self._t("cleanup_delete_group"))
            for key in ("keep", "delete"):
                previous = widgets.get(f"{key}_previous_page")
                next_page = widgets.get(f"{key}_next_page")
                if previous is not None:
                    previous.configure(text=self._t("cleanup_page_previous"))
                if next_page is not None:
                    next_page.configure(text=self._t("cleanup_page_next"))
            headings = {
                "name": "cleanup_column_name", "version": "cleanup_column_version",
                "archive": "cleanup_column_archive", "profiles": "cleanup_column_profiles",
            }
            for tree in (self.cleanup_keep_tree, self.cleanup_delete_tree):
                for column, key in headings.items():
                    tree.heading(column, text=self._t(key))
            if self.cleanup_plan is not None:
                self._render_cleanup_tree_page("keep")
                self._render_cleanup_tree_page("delete")

    def _cleanup_vortex_executable(self) -> str:
        transfer = getattr(self, "transfer_panel", None)
        variable = getattr(transfer, "vortex_executable_var", None)
        try:
            return str(variable.get() or "").strip().strip('"') if variable is not None else ""
        except (tk.TclError, AttributeError):
            return ""

    def _cleanup_vortex_instance_path(self, instance_number: int, *anchors: str | Path | None) -> Path:
        return cleanup_vortex_instance_user_data_path(
            instance_number,
            anchor_paths=list(anchors) + [
                self.cleanup_root_var.get(),
                getattr(self, "shared_vortex_user_data_path", ""),
                getattr(self, "backup_manager_paths", {}).get("Vortex", ""),
            ],
            vortex_executable=self._cleanup_vortex_executable() or None,
        )

    def _set_cleanup_vortex_instance_from_path(self, path: str | Path | None) -> None:
        number = infer_cleanup_vortex_instance_number(path)
        if number is not None:
            self.cleanup_vortex_instance_var.set(str(number))

    def _reset_cleanup_game_selection(self) -> None:
        self.cleanup_game_var.set("")
        self.cleanup_game_map.clear()
        self.cleanup_game_combo.configure(values=[])
        self._clear_cleanup_preview()

    def _on_cleanup_manager_changed(self, _event: Any = None) -> None:
        manager = self.cleanup_manager_var.get()
        if manager == "Vortex":
            previous_root = self.cleanup_root_var.get().strip().strip('"')
            candidate_roots = [
                previous_root,
                str(self.shared_vortex_user_data_path or ""),
                str(self.backup_manager_paths.get("Vortex", "") or ""),
            ]
            selected_anchor = ""
            selected_number: int | None = None
            from .cleanup import resolve_cleanup_source
            for candidate in candidate_roots:
                if not candidate:
                    continue
                inferred = infer_cleanup_vortex_instance_number(candidate)
                try:
                    detected_manager, detected_root = resolve_cleanup_source("MO2", candidate)
                except (OSError, RuntimeError, ValueError):
                    # An installation/data container can legitimately contain
                    # several instances. The explicit selector below resolves
                    # that ambiguity instead of guessing one.
                    continue
                if detected_manager == "Vortex":
                    selected_anchor = str(detected_root)
                    selected_number = infer_cleanup_vortex_instance_number(detected_root) or inferred
                    break
                if inferred is not None and selected_number is None:
                    selected_number = inferred
                    selected_anchor = candidate

            if selected_number is None:
                transfer = getattr(self, "transfer_panel", None)
                transfer_number = getattr(transfer, "vortex_instance_var", None)
                try:
                    selected_number = int(transfer_number.get()) if transfer_number is not None else 1
                except (TypeError, ValueError, tk.TclError):
                    selected_number = 1
            selected_number = min(10, max(1, int(selected_number)))
            self.cleanup_vortex_instance_var.set(str(selected_number))
            self.cleanup_vortex_instance_combo.configure(state="readonly")
            selected_path = self._cleanup_vortex_instance_path(selected_number, selected_anchor, *candidate_roots)
            self.cleanup_root_var.set(str(selected_path))
        else:
            self.cleanup_vortex_instance_combo.configure(state="disabled")
            self.cleanup_root_var.set(str(self.backup_manager_paths.get("MO2", "")))

        self._update_cleanup_option_visibility()
        self._reset_cleanup_game_selection()

    def _show_cleanup_vortex_instance(self, *_args: Any) -> None:
        """Show the instance selector only for Vortex."""
        for key in ("vortex_instance_label", "vortex_instance_combo"):
            widget = self._cleanup_widgets[key]
            if self.cleanup_manager_var.get() == "Vortex":
                widget.grid()
            else:
                widget.grid_remove()

    def _on_cleanup_vortex_instance_changed(self, _event: Any = None) -> None:
        if self.cleanup_manager_var.get() != "Vortex":
            return
        try:
            number = int(self.cleanup_vortex_instance_var.get())
            if number < 1 or number > 10:
                raise ValueError
        except (TypeError, ValueError):
            messagebox.showwarning(
                self._t("cleanup_error_title"),
                self._t("cleanup_vortex_instance_invalid"),
            )
            return
        current_root = self.cleanup_root_var.get().strip().strip('"')
        selected_path = self._cleanup_vortex_instance_path(number, current_root)
        self.cleanup_root_var.set(str(selected_path))
        self._reset_cleanup_game_selection()
        self.cleanup_status_var.set(
            self._t("cleanup_vortex_instance_selected", instance=number, path=str(selected_path))
        )

    def _on_cleanup_mode_changed(self, selected: str) -> None:
        if self.cleanup_mode_vars[selected].get():
            for key, variable in self.cleanup_mode_vars.items():
                if key != selected:
                    variable.set(False)
            self.cleanup_game_category_var.set(False)
            _clear_category_and_folder(self)
            self.cleanup_gamefolder_var.set(False)
        self._update_cleanup_option_visibility()
        self._clear_cleanup_preview()

    def _on_cleanup_game_category_changed(self) -> None:
        """Select game-category removal for the currently selected manager."""
        if self.cleanup_game_category_var.get():
            for variable in self.cleanup_mode_vars.values():
                variable.set(False)
            _clear_category_and_folder(self)
            self.cleanup_gamefolder_var.set(False)
            # Do not silently switch managers: MO2 and Vortex have separate
            # category planners, roots, and safety checks.
            self._on_cleanup_manager_changed()
            return
        self._update_cleanup_option_visibility()
        self._clear_cleanup_preview()

    def _on_cleanup_category_and_folder_changed(self) -> None:
        """Select game-category removal together with the cleanup of the registered game folder."""
        if self.cleanup_category_and_folder_var.get():
            for variable in self.cleanup_mode_vars.values():
                variable.set(False)
            self.cleanup_game_category_var.set(False)
            self.cleanup_gamefolder_var.set(False)
            self._on_cleanup_manager_changed()
            return
        self._update_cleanup_option_visibility()
        self._clear_cleanup_preview()

    def _on_cleanup_gamefolder_changed(self) -> None:
        if self.cleanup_gamefolder_var.get():
            for variable in self.cleanup_mode_vars.values():
                variable.set(False)
            self.cleanup_game_category_var.set(False)
            _clear_category_and_folder(self)
        self._update_cleanup_option_visibility()
        self._clear_cleanup_preview()
        # Game-folder discovery is intentionally deferred until this mode is
        # selected, so Delete & Clean does not scan installed games on startup.
        if self.cleanup_gamefolder_var.get() and self.cleanup_gamefolder_detected_count is None:
            self._start_cleanup_gamefolder_detection()

    def _update_cleanup_option_visibility(self) -> None:
        """Show each cleanup configuration only for its matching operation."""
        source = self._cleanup_widgets.get("source_group")
        standalone = bool(self.cleanup_gamefolder_var.get())
        game_category_selected = bool(
            getattr(self, "cleanup_game_category_var", None)
            and self.cleanup_game_category_var.get()
        ) or _category_and_folder_selected(self)
        manager_selected = any(variable.get() for variable in self.cleanup_mode_vars.values()) or game_category_selected

        manager_combo = self._cleanup_widgets.get("manager_combo")
        if manager_combo is not None:
            manager_combo.configure(state="readonly")

        if source is not None:
            if manager_selected and not standalone:
                source.grid()
            else:
                source.grid_remove()

        not_installed = self.cleanup_mode_vars.get("not_installed")
        for key in ("add_instance_note", "add_instance"):
            widget = self._cleanup_widgets.get(key)
            if widget is not None:
                widget.grid() if not_installed is not None and not_installed.get() else widget.grid_remove()

        # Keep the game-folder checkbox visible so the user can enable this
        # mode, but hide its path, auto-detection and protection-list controls
        # until the checkbox is selected.
        gamefolder_controls = (
            "gamefolder_description", "gamefolder_path_label", "gamefolder_entry",
            "browse_gamefolder", "detect_gamefolder", "gamefolder_detection_note",
            "open_rules", "gamefolder_detection_status",
        )
        for key in gamefolder_controls:
            widget = self._cleanup_widgets.get(key)
            if widget is None:
                continue
            if standalone:
                widget.grid()
            else:
                widget.grid_remove()

    def _cancel_cleanup_tree_rendering(self) -> None:
        # Older builds used after()-scheduled batches. Keep this defensive
        # cancellation for a live-updated UI, but the paged renderer below no
        # longer schedules an unbounded queue of Treeview insertions.
        jobs = getattr(self, "_cleanup_tree_render_jobs", {})
        for tree_key, after_id in list(jobs.items()):
            try:
                tree = self.nametowidget(tree_key)
                tree.after_cancel(after_id)
            except (tk.TclError, KeyError):
                pass
        jobs.clear()
        generations = getattr(self, "_cleanup_tree_render_generations", {})
        generations.clear()

    def _update_cleanup_apply_state(self) -> None:
        can_apply = (
            not getattr(self, "cleanup_worker_running", False)
            and _cleanup_has_work(getattr(self, "cleanup_plan", None))
        )
        self.cleanup_apply_button.configure(state="normal" if can_apply else "disabled")

    def _clear_cleanup_preview(self) -> None:
        self.cleanup_plan = None
        self.cleanup_pending_signature = None
        self.cleanup_apply_button.configure(state="disabled")
        self._cancel_cleanup_tree_rendering()
        self.cleanup_preview_rows = {"keep": [], "delete": []}
        self.cleanup_preview_pages = {"keep": 0, "delete": 0}
        self.cleanup_preview_rendered_rows = 0
        self.cleanup_preview_render_total = 0
        self.cleanup_preview_rendering = False
        for tree in (self.cleanup_keep_tree, self.cleanup_delete_tree):
            children = tree.get_children("")
            if children:
                tree.delete(*children)
        for key, page_var in (("keep", self.cleanup_keep_page_var), ("delete", self.cleanup_delete_page_var)):
            page_var.set("")
            for suffix in ("previous_page", "next_page"):
                button = self._cleanup_widgets.get(f"{key}_{suffix}")
                if button is not None:
                    button.configure(state="disabled")
        self._set_cleanup_progress("idle")

    def _browse_cleanup_root(self) -> None:
        current = self.cleanup_root_var.get().strip().strip('"') or str(Path.home())
        selected = filedialog.askdirectory(title=self._t("cleanup_choose_root"), initialdir=current)
        if selected:
            try:
                from .cleanup import resolve_cleanup_source
                manager, normalized_root = resolve_cleanup_source(self.cleanup_manager_var.get(), selected)
                if manager == "MO2":
                    remember_mo2_instance(normalized_root)
                self.cleanup_manager_var.set(manager)
                self.cleanup_root_var.set(str(normalized_root))
                if manager == "Vortex":
                    self.cleanup_vortex_instance_combo.configure(state="readonly")
                    self._set_cleanup_vortex_instance_from_path(normalized_root)
                    self.shared_vortex_user_data_path = str(normalized_root)
                    self.backup_manager_paths["Vortex"] = str(normalized_root)
                else:
                    self.cleanup_vortex_instance_combo.configure(state="disabled")
            except (OSError, RuntimeError, ValueError):
                self.cleanup_root_var.set(selected)
            self.cleanup_game_var.set("")
            self.cleanup_game_map.clear()
            self.cleanup_game_combo.configure(values=[])
            self._clear_cleanup_preview()

    def _add_cleanup_instance(self) -> None:
        """Let the user name an MO2 or Vortex instance that MMT did not find."""
        selected = filedialog.askdirectory(title=self._t("cleanup_add_instance"), initialdir=str(Path.home()))
        if not selected:
            return
        try:
            from .cleanup_not_installed import remember_instance
            manager, root = remember_instance(selected)
        except (OSError, RuntimeError, ValueError):
            messagebox.showwarning(self._t("cleanup_warning_title"), self._t("cleanup_add_instance_invalid", path=selected))
            return
        self._clear_cleanup_preview()
        self.cleanup_status_var.set(self._t("cleanup_instance_added", instance=f"{manager}: {root}"))

    def _browse_cleanup_gamefolder(self) -> None:
        current = self.cleanup_game_folder_var.get().strip().strip('"') or str(Path.home())
        selected = filedialog.askdirectory(title=self._t("cleanup_choose_gamefolder"), initialdir=current)
        if selected:
            self.cleanup_game_folder_var.set(selected)
            self._clear_cleanup_preview()

    def _cleanup_gamefolder_detection_status(self) -> str:
        if self.cleanup_gamefolder_detect_running:
            return self._t("cleanup_detecting_gamefolders")
        path = self.cleanup_game_folder_var.get().strip().strip('"')
        item = self.cleanup_gamefolder_candidate_meta.get(os.path.normcase(path)) if path else None
        if item:
            return self._t(
                "cleanup_detected_path_selected", game=item.get("game_name", ""),
                variant=item.get("variant", ""), source=item.get("source", ""),
            )
        count = self.cleanup_gamefolder_detected_count
        if count is None:
            return self._t("cleanup_detect_gamefolder_hint")
        if count < 0:
            return self._t("cleanup_detected_path_failed")
        if count == 0:
            return self._t("cleanup_detected_path_none")
        if count > 1:
            return self._t("cleanup_detected_path_multiple", count=count)
        return self._t("cleanup_detect_gamefolder_hint")

    def _on_cleanup_gamefolder_path_selected(self, _event: Any = None) -> None:
        selected = self.cleanup_game_folder_var.get().strip()
        path_from_label = self.cleanup_gamefolder_label_to_path.get(selected)
        if path_from_label:
            self.cleanup_game_folder_var.set(path_from_label)
        self._clear_cleanup_preview()
        path = self.cleanup_game_folder_var.get().strip().strip('"')
        item = self.cleanup_gamefolder_candidate_meta.get(os.path.normcase(path))
        if item:
            self.cleanup_gamefolder_detection_status_var.set(self._t(
                "cleanup_detected_path_selected", game=item.get("game_name", ""),
                variant=item.get("variant", ""), source=item.get("source", ""),
            ))

    def _start_cleanup_gamefolder_detection(self) -> None:
        if self.cleanup_gamefolder_detect_running:
            return
        self.cleanup_gamefolder_detect_running = True
        if hasattr(self, "cleanup_gamefolder_detection_status_var"):
            self.cleanup_gamefolder_detection_status_var.set(self._t("cleanup_detecting_gamefolders"))
        detect_button = self._cleanup_widgets.get("detect_gamefolder")
        if detect_button is not None:
            detect_button.configure(state="disabled")

        def worker() -> None:
            try:
                from .cleanup import detect_installed_game_folders
                candidates = detect_installed_game_folders(self.cleanup_rules_file)
                self.messages.put(("cleanup_gamefolder_candidates_ready", candidates))
            except Exception as exc:
                self.messages.put(("cleanup_gamefolder_detection_error", str(exc)))
            finally:
                self.messages.put(("cleanup_gamefolder_detection_done",))

        threading.Thread(target=worker, daemon=True).start()

    def _open_cleanup_rules(self) -> None:
        try:
            if os.name == "nt":
                os.startfile(self.cleanup_rules_file)  # type: ignore[attr-defined]
            else:
                import subprocess
                subprocess.Popen(["xdg-open", str(self.cleanup_rules_file)])
        except Exception as exc:
            messagebox.showerror(self._t("cleanup_error_title"), str(exc))

    def _selected_cleanup_game_id(self) -> str | None:
        return self.cleanup_game_map.get(self.cleanup_game_var.get())

    def _cleanup_selection_signature(self) -> tuple[str, ...]:
        if self.cleanup_gamefolder_var.get():
            return (
                "gamefolder",
                str(Path(self.cleanup_game_folder_var.get().strip().strip('"')).expanduser()),
                str(Path(self.cleanup_rules_file).expanduser()),
            )
        mode = (
            "category_and_folder" if _category_and_folder_selected(self)
            else "game_category" if getattr(self, "cleanup_game_category_var", None) and self.cleanup_game_category_var.get()
            else next((key for key, value in self.cleanup_mode_vars.items() if value.get()), "")
        )
        return (
            self.cleanup_manager_var.get().strip().casefold(),
            self.cleanup_vortex_instance_var.get().strip(),
            str(Path(self.cleanup_root_var.get().strip().strip('"')).expanduser()),
            str(self._selected_cleanup_game_id() or "").casefold(),
            mode,
        )

    def _selected_cleanup_operation(self) -> tuple[str | None, bool]:
        """Return the backend mode and whether the distinct game-category action is selected."""
        game_category = bool(
            getattr(self, "cleanup_game_category_var", None)
            and self.cleanup_game_category_var.get()
        ) or _category_and_folder_selected(self)
        if game_category:
            # Use the selected manager's dedicated category planner.
            return "game_category", True
        return next((key for key, value in self.cleanup_mode_vars.items() if value.get()), None), False

    def _load_cleanup_games(self) -> None:
        if self.cleanup_worker_running:
            return
        manager = self.cleanup_manager_var.get()
        root = self.cleanup_root_var.get().strip().strip('"')
        if not root:
            messagebox.showwarning(self._t("cleanup_error_title"), self._t("cleanup_root_missing"))
            return
        try:
            from .cleanup import resolve_cleanup_source
            manager, normalized_root = resolve_cleanup_source(manager, root)
            if manager == "MO2":
                remember_mo2_instance(normalized_root)
            self.cleanup_manager_var.set(manager)
            self.cleanup_root_var.set(str(normalized_root))
            root = str(normalized_root)
            if manager == "Vortex":
                self.cleanup_vortex_instance_combo.configure(state="readonly")
                self._set_cleanup_vortex_instance_from_path(normalized_root)
                self.shared_vortex_user_data_path = root
                self.backup_manager_paths["Vortex"] = root
        except (OSError, RuntimeError, ValueError) as exc:
            messagebox.showerror(self._t("cleanup_error_title"), str(exc))
            return
        if manager in {"MO2", "Vortex"} and not confirm_and_close_running_mod_managers(
            self, self._t, manager_names=(manager,), status_var=self.cleanup_status_var,
        ):
            return
        self.cleanup_worker_running = True
        self.cleanup_preview_button.configure(state="disabled")
        self.cleanup_status_var.set(self._t("cleanup_loading_games"))
        def worker() -> None:
            try:
                from .cleanup import list_cleanup_games
                from .vortex_direct import ensure_mod_managers_closed
                ensure_mod_managers_closed(manager_names=(manager,))
                games = list_cleanup_games(manager, root)
                self.messages.put(("cleanup_games_ready", games))
            except Exception as exc:
                self.messages.put(("cleanup_error", str(exc)))
            finally:
                self.messages.put(("cleanup_worker_done",))
        threading.Thread(target=worker, daemon=True).start()

    def _start_cleanup_preview(self) -> None:
        if self.cleanup_worker_running:
            return
        gamefolder_enabled = bool(self.cleanup_gamefolder_var.get())
        mode, game_category_enabled = self._selected_cleanup_operation()
        game_folder = self.cleanup_game_folder_var.get().strip().strip('"')

        if gamefolder_enabled:
            if not game_folder:
                messagebox.showwarning(self._t("cleanup_warning_title"), self._t("cleanup_gamefolder_missing"))
                return
            # This mode is independent of MO2/Vortex; the game ID and store
            # edition are identified from the selected folder and protection rules.
            manager = "GameFolder"
            root = game_folder
            game_id = None
            mode = None
        else:
            manager = self.cleanup_manager_var.get()
            root = self.cleanup_root_var.get().strip().strip('"')
            try:
                from .cleanup import resolve_cleanup_source
                manager, normalized_root = resolve_cleanup_source(manager, root)
                if manager == "MO2":
                    remember_mo2_instance(normalized_root)
                self.cleanup_manager_var.set(manager)
                self.cleanup_root_var.set(str(normalized_root))
                root = str(normalized_root)
                if manager == "Vortex":
                    self.cleanup_vortex_instance_combo.configure(state="readonly")
                    self._set_cleanup_vortex_instance_from_path(normalized_root)
                    self.shared_vortex_user_data_path = root
                    self.backup_manager_paths["Vortex"] = root
            except (OSError, RuntimeError, ValueError) as exc:
                messagebox.showerror(self._t("cleanup_error_title"), str(exc))
                return
            game_id = self._selected_cleanup_game_id()
            if not mode:
                messagebox.showwarning(self._t("cleanup_warning_title"), self._t("cleanup_select_option"))
                return
            if not root:
                messagebox.showwarning(self._t("cleanup_error_title"), self._t("cleanup_root_missing"))
                return
            if not game_id:
                messagebox.showwarning(self._t("cleanup_warning_title"), self._t("cleanup_load_game_first"))
                return

        # The dedicated checkbox alone requests game-category removal. Vortex additionally performs Stop Managing; MO2 removes
        # the selected instance's installed mods and profiles.
        forget_game = bool(manager == "Vortex" and game_category_enabled)
        with_game_folder = _category_and_folder_selected(self)

        from .cleanup import cleanup_manager_names
        managers = cleanup_manager_names(manager, mode)
        if manager in {"MO2", "Vortex"} and not confirm_and_close_running_mod_managers(
            self, self._t, manager_names=managers, status_var=self.cleanup_status_var,
        ):
            return
        self._clear_cleanup_preview()
        self.cleanup_worker_running = True
        self.cleanup_preview_button.configure(state="disabled")
        self.cleanup_status_var.set(self._t("cleanup_scanning"))
        self._set_cleanup_progress("scanning")
        selection_signature = self._cleanup_selection_signature()
        self.cleanup_pending_signature = selection_signature

        def worker() -> None:
            scan_started = time.perf_counter()
            scan_started_at = datetime.now().astimezone()
            started_at_text = scan_started_at.isoformat(timespec="seconds")
            instance_note = f", instance={self.cleanup_vortex_instance_var.get()}" if manager == "Vortex" else ""
            elevated_note = "unknown"
            if os.name == "nt":
                try:
                    from .windows_elevation import is_process_elevated
                    elevated_note = "yes" if is_process_elevated() else "no"
                except Exception:
                    elevated_note = "unavailable"
            self.messages.put((
                "cleanup_log",
                f"Cleanup scan started: manager={manager}{instance_note}, game={game_id or 'auto-detect'}, mode={mode or 'gamefolder'}, elevated={elevated_note}, started_at={started_at_text}",
                logging.INFO,
            ))
            try:
                from .cleanup import build_cleanup_plan
                if manager != "GameFolder":
                    from .vortex_direct import ensure_mod_managers_closed
                    ensure_mod_managers_closed(manager_names=managers)
                if with_game_folder:
                    from .cleanup_category_and_folder import build_category_and_folder_plan
                    plan = build_category_and_folder_plan(manager, root, str(game_id), self.cleanup_rules_file)
                    self.messages.put(("cleanup_log", f"Registered game folder: {plan['game_folder_plan']['root']}", logging.INFO))
                else:
                    plan = build_cleanup_plan(
                        manager, root, game_id=game_id, mode=mode,
                        game_folder=game_folder if gamefolder_enabled else None,
                        rules_file=self.cleanup_rules_file if gamefolder_enabled else None,
                        forget_game=forget_game,
                    )
                plan["_ui_selection_signature"] = selection_signature
                summary = plan.get("summary", {})
                scan_finished_at = datetime.now().astimezone()
                finished_at_text = scan_finished_at.isoformat(timespec="seconds")
                scan_seconds = time.perf_counter() - scan_started
                gamefolder_info = plan.get("gamefolder", {}) if isinstance(plan.get("gamefolder"), dict) else {}
                addon_names = [str(item.get("name") or item.get("id") or "")
                               for item in gamefolder_info.get("addon_categories", []) if isinstance(item, dict)]
                addon_summary = ", ".join(name for name in addon_names if name) or "none"
                category_inventory = (
                    plan.get("vortex_game_category_inventory")
                    if isinstance(plan.get("vortex_game_category_inventory"), dict)
                    else plan.get("mo2_game_category_inventory")
                    if isinstance(plan.get("mo2_game_category_inventory"), dict) else {}
                )
                deployment_purge = plan.get("vortex_game_category_deployment_purge") if isinstance(plan.get("vortex_game_category_deployment_purge"), dict) else {}
                if plan.get("vortex_game_category"):
                    category_note = (
                        f", category_files={category_inventory.get('files', 0)}, category_folders={category_inventory.get('folders', 0)}, "
                        f"category_bytes={category_inventory.get('bytes', 0)}, registered_mods={plan.get('vortex_game_category_registered_mods', 0)}, "
                        f"category_profiles={plan.get('vortex_game_category_profile_count', 0)}, "
                        f"deployment_status={deployment_purge.get('status', 'unknown')}, "
                        f"manifest_files={deployment_purge.get('file_count', 0)}, "
                        f"deployment_unlink={deployment_purge.get('unlink_count', 0)}, "
                        f"external_deployed_preserved={deployment_purge.get('external_count', 0)}, "
                        f"deployment_missing={deployment_purge.get('missing_count', 0)}"
                    )
                elif plan.get("mo2_game_category"):
                    category_note = (
                        f", category_files={category_inventory.get('files', 0)}, category_folders={category_inventory.get('folders', 0)}, "
                        f"category_bytes={category_inventory.get('bytes', 0)}, installed_mods={plan.get('mo2_game_category_mod_count', 0)}, "
                        f"category_profiles={plan.get('mo2_game_category_profile_count', 0)}, downloads=preserved"
                    )
                else:
                    category_note = ""
                self.messages.put(("cleanup_log", f"Scan complete: game={plan.get('game_name')}, edition={gamefolder_info.get('variant', '')}, add-on categories={addon_summary}, profiles={summary.get('profile_count', 0)}, keep={summary.get('keep_count', 0)}, delete={summary.get('delete_count', 0)}, paths={summary.get('path_count', 0)}{category_note}, finished_at={finished_at_text}", logging.INFO))
                phase_lines: list[str] = []
                for phase in plan.get("scan_phase_timings", []) if isinstance(plan.get("scan_phase_timings"), list) else []:
                    if not isinstance(phase, dict):
                        continue
                    phase_name = str(phase.get("phase") or "").strip()
                    if not phase_name:
                        continue
                    try:
                        phase_seconds = float(phase.get("elapsed_seconds") or 0.0)
                    except (TypeError, ValueError):
                        phase_seconds = 0.0
                    counts = phase.get("counts") if isinstance(phase.get("counts"), dict) else {}
                    count_note = ",".join(f"{key}={value}" for key, value in counts.items())
                    suffix = f"({count_note})" if count_note else ""
                    phase_lines.append(f"{phase_name}={phase_seconds:.3f}s{suffix}")
                fingerprint_stats = plan.get("_payload_fingerprint_stats") if isinstance(plan.get("_payload_fingerprint_stats"), dict) else {}
                if fingerprint_stats:
                    phase_lines.append(
                        "payload_fingerprint="
                        f"{float(fingerprint_stats.get('elapsed_seconds') or 0.0):.3f}s"
                    )
                phase_note = f" phase_breakdown=[{', '.join(phase_lines)}]" if phase_lines else ""
                self.messages.put(("cleanup_log", f"Scan timing: started_at={started_at_text} finished_at={finished_at_text} elapsed={scan_seconds:.3f}s ({scan_seconds / 60:.2f}min) keep_entries={summary.get('keep_count', 0)} delete_entries={summary.get('delete_count', 0)} recycle_paths={summary.get('path_count', 0)}{phase_note}", logging.INFO))
                self.messages.put(("cleanup_preview_ready", plan))
            except Exception as exc:
                scan_finished_at = datetime.now().astimezone()
                finished_at_text = scan_finished_at.isoformat(timespec="seconds")
                scan_seconds = time.perf_counter() - scan_started
                self.messages.put(("cleanup_log", f"Cleanup scan ended with error: started_at={started_at_text} finished_at={finished_at_text} elapsed={scan_seconds:.3f}s ({scan_seconds / 60:.2f}min)", logging.INFO))
                self.messages.put(("cleanup_error", str(exc)))
            finally:
                self.messages.put(("cleanup_worker_done",))
        threading.Thread(target=worker, daemon=True).start()

    def _cleanup_step_plan(self, first: str) -> tuple[str, ...]:
        """Return the operations of a clean-up preview or of its execution."""
        if first == "scanning":
            return "scanning", "rendering"
        plan = getattr(self, "cleanup_plan", None)
        plan = plan if isinstance(plan, dict) else {}
        if plan.get("vortex_game_category"):
            work = ("vortex_deployment_purge", "deleting_game_category")
        elif plan.get("mo2_game_category"):
            work = ("deleting_game_category",)
        else:
            work = ("recycling",)
        after = ("recycling",) if plan.get("game_folder_plan") else ()
        return "revalidating", "validating", *work, "metadata", *after

    def _set_cleanup_progress(self, phase: str, completed: int = 0, total: int = 0, **details: Any) -> None:
        """Update the Delete & Clean progress indicator on the Tk thread."""
        bar = getattr(self, "cleanup_progress", None)
        label = getattr(self, "cleanup_progress_var", None)
        if bar is None or label is None:
            return
        if phase in {"scanning", "revalidating"}:
            self._cleanup_steps = StepNumbers(self._cleanup_step_plan(phase))
        steps = getattr(self, "_cleanup_steps", None)
        step = {
            "recycling_started": "recycling", "recycling_paths": "recycling",
            "deleting_game_category_started": "deleting_game_category",
            "vortex_deployment_purge_started": "vortex_deployment_purge",
        }.get(phase, phase)

        def show(text: str) -> None:
            """Put the number of the running operation in front of the text."""
            if steps is not None:
                number, total_steps = steps.position(step)
                text = f"{number}/{total_steps} {text}"
            label.set(text)

        try:
            if phase in {"scanning", "revalidating", "validating", "recycling_started", "deleting_game_category_started", "vortex_deployment_purge_started", "metadata"}:
                bar.stop()
                bar.configure(mode="indeterminate", maximum=100)
                bar.start(12)
                if phase == "recycling_started":
                    show(self._t("cleanup_progress_recycling"))
                elif phase == "deleting_game_category_started":
                    show(self._t("cleanup_progress_permanent_deletion"))
                elif phase == "vortex_deployment_purge_started":
                    show(self._t("cleanup_progress_permanent_deletion"))
                else:
                    show(self._t(f"cleanup_progress_{phase}"))
            elif phase == "rendering":
                bar.stop()
                safe_total = max(1, int(total))
                bar.configure(mode="determinate", maximum=safe_total)
                bar["value"] = min(safe_total, max(0, int(completed)))
                show(self._t("cleanup_progress_rendering", current=max(0, int(completed)), total=max(0, int(total))))
            elif phase == "preview_ready":
                bar.stop()
                bar.configure(mode="determinate", maximum=100)
                bar["value"] = 100
                show(self._t("cleanup_progress_preview_ready", keep=int(details.get("keep", 0)),
                                delete=int(details.get("delete", 0))))
            elif phase == "recycling":
                bar.stop()
                if int(total) > 0:
                    percent = max(0, min(100, round(100 * int(completed) / int(total))))
                    bar.configure(mode="determinate", maximum=100)
                    bar["value"] = percent
                    show(self._t("cleanup_progress_delete_percent", percent=percent))
                else:
                    bar.configure(mode="indeterminate", maximum=100)
                    bar.start(12)
                    show(self._t("cleanup_progress_recycling"))
            elif phase in {"deleting_game_category", "vortex_deployment_purge"}:
                bar.stop()
                if int(total) > 0:
                    percent = max(0, min(100, round(100 * int(completed) / int(total))))
                    bar.configure(mode="determinate", maximum=100)
                    bar["value"] = percent
                    show(self._t("cleanup_progress_permanent_delete_percent", percent=percent))
                else:
                    bar.configure(mode="indeterminate", maximum=100)
                    bar.start(12)
                    show(self._t("cleanup_progress_permanent_deletion"))
            elif phase == "recycling_paths":
                bar.stop()
                safe_total = max(1, int(total))
                bar.configure(mode="determinate", maximum=safe_total)
                bar["value"] = min(safe_total, max(0, int(completed)))
                show(self._t("cleanup_progress_delete_paths", current=max(0, int(completed)),
                                total=max(0, int(total))))
            elif phase == "complete":
                bar.stop()
                bar.configure(mode="determinate", maximum=100)
                bar["value"] = 100
                show(self._t("cleanup_progress_complete"))
            elif phase == "failed":
                bar.stop()
                bar.configure(mode="determinate", maximum=100)
                show(self._t("cleanup_progress_failed"))
            else:  # idle
                bar.stop()
                bar.configure(mode="determinate", maximum=100)
                bar["value"] = 0
                label.set("")
        except tk.TclError:
            return

    def _change_cleanup_page(self, key: str, delta: int) -> None:
        rows = self.cleanup_preview_rows.get(key, [])
        page_count = max(1, (len(rows) + self.cleanup_preview_page_size - 1) // self.cleanup_preview_page_size)
        current = int(self.cleanup_preview_pages.get(key, 0))
        next_page = max(0, min(page_count - 1, current + int(delta)))
        if next_page == current:
            return
        self.cleanup_preview_pages[key] = next_page
        self._render_cleanup_tree_page(key)

    def _render_cleanup_tree_page(self, key: str) -> None:
        """Render one bounded page instead of inserting the entire file inventory into Tk."""
        if key == "keep":
            tree = self.cleanup_keep_tree
            page_var = self.cleanup_keep_page_var
        elif key == "delete":
            tree = self.cleanup_delete_tree
            page_var = self.cleanup_delete_page_var
        else:
            return
        rows = self.cleanup_preview_rows.get(key, [])
        page_size = max(1, int(self.cleanup_preview_page_size))
        page_count = max(1, (len(rows) + page_size - 1) // page_size)
        page = max(0, min(page_count - 1, int(self.cleanup_preview_pages.get(key, 0))))
        self.cleanup_preview_pages[key] = page
        start = page * page_size
        page_rows = rows[start:start + page_size]
        children = tree.get_children("")
        if children:
            tree.delete(*children)
        for item in page_rows:
            present = item.get("profiles") if isinstance(item.get("profiles"), list) else []
            active = item.get("active_profiles") if isinstance(item.get("active_profiles"), list) else []
            if present or active:
                profiles = self._t(
                    "cleanup_profile_membership",
                    present=", ".join(str(value) for value in present) or "—",
                    active=", ".join(str(value) for value in active) or "—",
                )
            else:
                profiles = str(item.get("status") or "")
            tree.insert("", "end", values=(
                item.get("name") or item.get("key") or "",
                item.get("version") or "",
                item.get("archive") or "",
                profiles,
            ))
        end = min(len(rows), start + len(page_rows))
        label = self._t("cleanup_page_status", page=page + 1, pages=page_count,
                        start=(start + 1 if page_rows else 0), end=end, total=len(rows))
        page_var.set(label)
        previous = self._cleanup_widgets.get(f"{key}_previous_page")
        next_page_button = self._cleanup_widgets.get(f"{key}_next_page")
        if previous is not None:
            previous.configure(state="normal" if page > 0 else "disabled")
        if next_page_button is not None:
            next_page_button.configure(state="normal" if page + 1 < page_count else "disabled")

        if self.cleanup_preview_rendering:
            self.cleanup_preview_rendered_rows += len(page_rows)
            self._set_cleanup_progress("rendering", self.cleanup_preview_rendered_rows,
                                       self.cleanup_preview_render_total)
        if self.cleanup_preview_rendering and self.cleanup_preview_rendered_rows >= self.cleanup_preview_render_total:
            summary = self.cleanup_plan.get("summary", {}) if isinstance(self.cleanup_plan, dict) else {}
            self._set_cleanup_progress("preview_ready", keep=summary.get("keep_count", len(self.cleanup_preview_rows.get("keep", []))),
                                       delete=summary.get("delete_count", len(self.cleanup_preview_rows.get("delete", []))))

    def _cleanup_failure_text(self, exc: Exception) -> str:
        """Say first what is already gone when only the game folder is left."""
        if not getattr(exc, "category_removed", False):
            return str(exc)
        option = self._t("cleanup_gamefolder_option").lstrip("⚠ ")
        return self._t("cleanup_category_and_folder_partial", option=option) + "\n\n" + str(exc)

    def _confirm_cleanup(self) -> None:
        plan = self.cleanup_plan
        if not isinstance(plan, dict):
            return
        has_vortex_forget_game = bool(plan.get("manager") == "Vortex" and plan.get("vortex_forget_game"))
        has_mo2_game_category = bool(plan.get("manager") == "MO2" and plan.get("mo2_game_category"))
        if not _cleanup_has_work(plan):
            messagebox.showinfo(self._t("cleanup_warning_title"), self._t("cleanup_nothing_to_delete"))
            return
        game_label = plan.get("game_name") or plan.get("game_id") or ""
        if plan.get("manager") == "GameFolder":
            game_label = f"{game_label} ({plan.get('gamefolder', {}).get('variant', 'unknown edition')})"
        if has_mo2_game_category:
            category_paths = [str(value) for value in plan.get("mo2_game_category_roots", []) if str(value)]
            confirmation = self._t("cleanup_mo2_game_category_confirm_message").format(
                game=game_label,
                paths="\n".join(category_paths) or self._t("cleanup_missing_path"),
                mods=int(plan.get("mo2_game_category_mod_count", 0)),
                profiles=int(plan.get("mo2_game_category_profile_count", 0)),
            )
        elif has_vortex_forget_game:
            deployment_status = str(plan.get("vortex_forget_game_deployment_status") or "unknown")
            deployment_warning_key = (
                "cleanup_game_category_deployment_ready_warning"
                if deployment_status == "ready"
                else "cleanup_game_category_deployment_skipped_warning"
                if deployment_status.startswith("skipped_")
                else "cleanup_game_category_deployment_not_required_warning"
            )
            confirmation = self._t("cleanup_game_category_confirm_message").format(
                game=game_label,
                path=plan.get("vortex_forget_game_path") or self._t("cleanup_missing_path"),
                deployment_warning=self._t(deployment_warning_key),
            )
        else:
            confirmation_key = (
                "cleanup_archives_confirm_message"
                if plan.get("mode") == "not_installed" else "cleanup_confirm_message"
            )
            confirmation = self._t(confirmation_key).format(
                game=game_label,
                mods=len(plan.get("delete", [])), archives=plan.get("not_installed_archives", 0),
                files=len(plan.get("paths_to_trash", [])),
                profiles=len(plan.get("profiles", [])), backup="",
            )
            if plan.get("manager") == "Vortex" and plan.get("mode") == "all":
                confirmation += "\n\n" + self._t("cleanup_vortex_full_game_reset_warning")
        folder_plan = plan.get("game_folder_plan")
        if folder_plan:
            confirmation = self._t("cleanup_category_and_folder_confirm_message").format(
                game=game_label, manager=plan.get("manager"),
                paths="\n".join(plan.get("paths_to_trash", [])) or self._t("cleanup_missing_path"),
                files=len(folder_plan.get("delete", [])), folder=folder_plan["root"],
            )
        # On Windows, let the Shell display the authoritative file list,
        # confirmation prompt, and progress dialog. Keep the Bridge's own
        # confirmation for non-Windows platforms or metadata-only cleanups.
        use_windows_shell_confirmation = (
            os.name == "nt" and bool(plan.get("paths_to_trash")) and not has_vortex_forget_game and not has_mo2_game_category
        )
        if not use_windows_shell_confirmation:
            if not messagebox.askyesno(self._t("cleanup_confirm_title"), confirmation, icon="warning"):
                return
        cleanup_manager = str(plan.get("manager") or "")
        from .cleanup import cleanup_manager_names
        if cleanup_manager in {"MO2", "Vortex"} and not confirm_and_close_running_mod_managers(
            self, self._t, manager_names=cleanup_manager_names(cleanup_manager, plan.get("mode")), status_var=self.cleanup_status_var,
        ):
            return
        try:
            shell_owner_hwnd = int(self.winfo_toplevel().winfo_id())
        except Exception:
            shell_owner_hwnd = None
        self.cleanup_worker_running = True
        self.cleanup_apply_button.configure(state="disabled")
        self.cleanup_preview_button.configure(state="disabled")
        self.cleanup_status_var.set(self._t("cleanup_deleting"))
        self._set_cleanup_progress("revalidating")
        approved_plan = plan
        def worker() -> None:
            context = None
            status = "success"
            try:
                # _new_context already attaches the single QueueLogHandler used
                # by this window. Adding another one here duplicated every
                # cleanup log record (including Run finished) in the GUI.
                context = self._new_context("manager-cleanup", Path(self.log_dir_var.get().strip() or self.project_root / "logs"))
                elevated_label = "unknown"
                if os.name == "nt":
                    try:
                        from .windows_elevation import is_process_elevated
                        elevated_label = "yes" if is_process_elevated() else "no"
                    except Exception:
                        elevated_label = "unavailable"
                self.messages.put(("cleanup_log", f"Cleanup deletion started: elevated={elevated_label}.", logging.INFO))
                from .cleanup import execute_cleanup_plan, CleanupOperationAborted

                last_progress = {"phase": None, "percent": None, "time": 0.0}

                def report_progress(phase: str, completed: int, total: int) -> None:
                    phase = str(phase)
                    try:
                        current = max(0, int(completed))
                        maximum = max(0, int(total))
                    except (TypeError, ValueError):
                        current, maximum = 0, 0
                    percent = round(100 * current / maximum) if maximum else None
                    now = time.perf_counter()
                    changed = phase != last_progress["phase"] or percent != last_progress["percent"]
                    finished = percent == 100
                    if changed and (finished or now - float(last_progress["time"]) >= 0.08):
                        self.messages.put(("cleanup_progress", phase, current, maximum))
                        last_progress.update({"phase": phase, "percent": percent, "time": now})

                execute = execute_cleanup_plan
                if folder_plan:
                    from .cleanup_category_and_folder import execute_category_and_folder_plan as execute
                result = execute(
                    approved_plan, logger=context.logger, shell_owner_hwnd=shell_owner_hwnd,
                    progress_callback=report_progress,
                )
                completed_path_count = len(result.get("permanently_deleted_paths", [])) + len(result.get("trashed_paths", []))
                self.messages.put(("cleanup_log", f"Cleanup complete: mods={result.get('mod_records', 0)}, archives={result.get('archives_removed', 0)}, paths={completed_path_count}, permanent_files={result.get('permanently_deleted_files', 0)}, permanent_directories={result.get('permanently_deleted_directories', 0)}", logging.INFO))
                self.messages.put(("cleanup_done", result, approved_plan))
            except CleanupOperationAborted as exc:
                status = "cancelled"
                if context:
                    context.logger.warning("Windows Shell cleanup cancelled or interrupted: %s", exc)
                # The preview is out of date as soon as one of its entries is gone.
                outdated = bool(exc.succeeded_paths or exc.already_missing_paths or getattr(exc, "category_removed", False))
                self.messages.put(("cleanup_cancelled", self._cleanup_failure_text(exc), outdated))
            except Exception as exc:
                status = "failed"
                if context:
                    context.logger.exception("Manager cleanup failed: %s", exc)
                self.messages.put(("cleanup_error", self._cleanup_failure_text(exc), True))
            finally:
                if context:
                    finish_run(context, status)
                self.messages.put(("cleanup_worker_done",))
        threading.Thread(target=worker, daemon=True).start()

    def _append_category_log(self, widget: Any, line: str, level: int | None = None) -> None:
        if widget is None:
            return
        try:
            widget.configure(state="normal")
            tag = log_level_tag(level)
            widget.insert("end", line + "\n", tag or ())
            widget.see("end")
            widget.configure(state="disabled")
        except tk.TclError:
            pass

    def _on_cleanup_mousewheel(self, event: Any) -> None:
        try:
            if self.main_notebook.select() != str(self.cleanup_page):
                return
            delta = -1 if getattr(event, "num", None) == 5 else 1 if getattr(event, "num", None) == 4 else int(-1 * (event.delta / 120))
            self.cleanup_canvas.yview_scroll(delta, "units")
        except (tk.TclError, AttributeError):
            return


    def _resize_backup_canvas(self, event: Any) -> None:
        try:
            requested_height = self.backup_content.winfo_reqheight()
            self.backup_canvas.itemconfigure(
                self._backup_canvas_window, width=event.width,
                height=max(event.height, requested_height),
            )
        except (tk.TclError, AttributeError):
            return

    def _on_backup_mousewheel(self, event: Any) -> None:
        try:
            if self.main_notebook.select() == str(self.backup_page):
                self.backup_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
        except (tk.TclError, AttributeError):
            return

    def _apply_backup_language(self) -> None:
        widgets = getattr(self, "_backup_widgets", {})
        if hasattr(self, "backup_status_var"):
            self._backup_default_status_text = refresh_status_if_default(
                self.backup_status_var, getattr(self, "_backup_default_status_text", ""),
                self._t("status_ready"),
            )
        backup_logs_frame = getattr(self, "backup_logs_frame", None)
        if backup_logs_frame is not None:
            try:
                backup_logs_frame.configure(text=self._t("logs_group"))
            except tk.TclError:
                pass
        for key, translation in {
            "intro": "backup_intro", "create_group": "backup_create_group",
            "selection_group": "backup_selection_group", "core_note": "backup_core_note",
            "manager_label": "backup_manager", "root_label": "backup_root",
            "output_label": "backup_output_dir", "browse_root": "browse",
            "browse_output": "browse", "restore_group": "backup_restore_group",
            "archive_label": "backup_file", "browse_archive": "browse",
            "payload_archive_label": "backup_payload_file", "payload_archive_help": "backup_payload_file_help",
            "browse_payload_archive": "browse", "load_archive": "backup_load", "preview": "backup_preview_idle",
        }.items():
            widget = widgets.get(key)
            if widget is None:
                continue
            try:
                if key == "preview":
                    continue  # The loaded/idle preview is stateful.
                widget.configure(text=self._t(translation))
            except tk.TclError:
                continue
        if getattr(self, "backup_create_button", None) is not None:
            self.backup_create_button.configure(text=self._t("backup_create"))
        for key, check in getattr(self, "_backup_selection_checks", {}).items():
            try:
                check.configure(text=(self._t("backup_include_mod_files") if key == "mod_files" else
                                      self._t("backup_include_downloads") if key == "downloads" else self._t(f"check_{key}")))
            except tk.TclError:
                pass
        if getattr(self, "backup_include_mod_files_check", None) is not None:
            self._update_backup_payload_option()
        for notice_key in ("local_mod_files_legal_notice", "local_mod_files_legal_notice_restore"):
            notice = getattr(self, "_backup_widgets", {}).get(notice_key)
            if notice is not None:
                try:
                    notice.configure(text=self._t("local_mod_files_legal_notice"))
                except tk.TclError:
                    pass
        if getattr(self, "backup_restore_button", None) is not None:
            self.backup_restore_button.configure(text=self._t("backup_restore"))
        if getattr(self, "backup_payload_browse_button", None) is not None:
            self.backup_payload_browse_button.configure(text=self._t("browse"))
        if getattr(self, "_backup_widgets", {}).get("restore_payload_group") is not None:
            self._backup_widgets["restore_payload_group"].configure(text=self._t("backup_restore_payload_group"))
        if getattr(self, "restore_mod_files_check", None) is not None:
            self.restore_mod_files_check.configure(text=self._t("backup_restore_mod_files"))
        if getattr(self, "restore_downloads_check", None) is not None:
            self.restore_downloads_check.configure(text=self._t("backup_restore_downloads"))
        self._refresh_backup_preview()

    def _on_backup_manager_changed(self, _event: Any = None) -> None:
        previous = getattr(self, "_last_backup_manager", "MO2")
        self.backup_manager_paths[previous] = self.backup_root_var.get().strip().strip('"')
        if previous == "MO2":
            self._backup_mo2_profile_membership_choice = bool(self.backup_selection_vars["profile_membership"].get())
        selected = self.backup_manager_var.get()
        self._last_backup_manager = selected
        if selected == "Vortex" and self.shared_vortex_user_data_path:
            self.backup_manager_paths["Vortex"] = self.shared_vortex_user_data_path
        self.backup_root_var.set(self.backup_manager_paths.get(selected, ""))
        self._update_backup_payload_option()

    def _update_backup_payload_option(self) -> None:
        """The full installed-mod payload backup is optional for either manager."""
        check = getattr(self, "backup_include_mod_files_check", None)
        if check is None:
            return
        # Do not reset the checkbox when the manager changes. Its default is
        # False, but an explicit user choice remains selected for either manager.
        check.configure(state="normal", text=self._t("backup_include_mod_files"))
        membership_check = self._backup_selection_checks.get("profile_membership")
        if membership_check is not None:
            if self.backup_manager_var.get().strip() == "Vortex":
                # Vortex state.v2 is backed up as one complete native database.
                self._backup_mo2_profile_membership_choice = bool(
                    self.backup_selection_vars["profile_membership"].get()
                ) if getattr(self, "_last_backup_manager", "Vortex") == "MO2" else self._backup_mo2_profile_membership_choice
                self.backup_selection_vars["profile_membership"].set(True)
                membership_check.configure(state="disabled")
            else:
                membership_check.configure(state="normal")
                self.backup_selection_vars["profile_membership"].set(
                    bool(self._backup_mo2_profile_membership_choice)
                )

    def _browse_backup_root(self) -> None:
        current = self.backup_root_var.get().strip().strip('"') or str(Path.home())
        chosen = filedialog.askdirectory(title=self._t("backup_choose_root"), initialdir=current)
        if chosen:
            manager = self.backup_manager_var.get()
            if manager == "Vortex":
                resolved = self._remember_vortex_user_data(chosen, origin="backup")
                chosen = str(resolved or resolve_vortex_user_data_folder(chosen))
            elif manager == "MO2":
                normalized = resolve_mo2_instance(chosen)
                remember_mo2_instance(normalized)
                chosen = str(normalized)
            self.backup_root_var.set(chosen)
            self.backup_manager_paths[manager] = chosen

    def _browse_backup_output(self) -> None:
        current = self.backup_output_dir_var.get().strip().strip('"') or str(default_backup_directory())
        chosen = filedialog.askdirectory(title=self._t("backup_choose_output"), initialdir=current)
        if chosen:
            self.backup_output_dir_var.set(chosen)

    def _browse_backup_archive(self) -> None:
        chosen = filedialog.askopenfilename(
            title=self._t("backup_choose_file"),
            filetypes=(("MO2/Vortex main backup (*.mvtbackup)", "*.mvtbackup"),),
        )
        if chosen:
            self.backup_archive_var.set(chosen)
            self.backup_payload_archive_var.set("")
            self._load_backup_archive()

    def _browse_backup_payload_archive(self) -> None:
        manifest = self.loaded_backup_manifest or {}
        descriptor = manifest.get("additional_payloads") if isinstance(manifest, dict) else None
        if not isinstance(descriptor, dict):
            messagebox.showinfo(self._t("backup_error_title"), self._t("backup_payload_not_available"))
            return
        current = self.backup_payload_archive_var.get().strip().strip('"')
        initialdir = str(Path(current).expanduser().parent) if current else (
            str(self.loaded_backup_archive_path.parent) if self.loaded_backup_archive_path else str(Path.home())
        )
        chosen = filedialog.askopenfilename(
            title=self._t("backup_choose_payload_file"),
            initialdir=initialdir,
            filetypes=(("Additional payload ZIP (*.zip)", "*.zip"),),
        )
        if chosen:
            self.backup_payload_archive_var.set(chosen)
            self._update_restore_payload_controls()
            self._refresh_backup_preview()

    def _selected_backup_payload_archive_path(self) -> Path | None:
        """Return the manually selected payload ZIP or the conventional sibling ZIP."""
        selected = self.backup_payload_archive_var.get().strip().strip('"')
        if selected:
            candidate = Path(selected).expanduser()
            return candidate.resolve() if candidate.is_file() else None
        manifest = self.loaded_backup_manifest or {}
        descriptor = manifest.get("additional_payloads") if isinstance(manifest, dict) else None
        if isinstance(descriptor, dict) and self.loaded_backup_archive_path is not None:
            candidate = self.loaded_backup_archive_path.parent / str(descriptor.get("filename") or "")
            if candidate.is_file():
                return candidate.resolve()
        return None

    def _refresh_backup_preview(self) -> None:
        if self.loaded_backup_manifest is None:
            self.backup_preview_var.set(self._t("backup_preview_idle"))
            return
        manifest = self.loaded_backup_manifest
        created = str(manifest.get("created_at") or "")
        roots = "\n".join(
            f"• {item.get('label', item.get('id'))}: {item.get('path')}"
            + (" — payload excluded; existing folder will be preserved"
               if not item.get("payload_included", True) else "")
            for item in manifest.get("roots", [])
        )
        mode_key = "backup_mode_full" if manifest["backup_mode"] == "full" else "backup_mode_manager_state"
        backup_selection = manifest["backup_selection"]
        labels = []
        for key in ("profile_membership", "save_games", "game_settings", "plugin_order", "mod_files", "downloads"):
            if backup_selection.get(key):
                labels.append(
                    self._t("backup_include_mod_files") if key == "mod_files" else
                    self._t("backup_include_downloads") if key == "downloads" else self._t(f"check_{key}")
                )
        selection_text = self._t("backup_preview_selection").format(
            data=", ".join(labels) if labels else self._t("backup_selection_none"),
        )
        sidecar = manifest.get("additional_payloads") if isinstance(manifest.get("additional_payloads"), dict) else None
        sidecar_text = ""
        if sidecar:
            sidecar_path = self._selected_backup_payload_archive_path()
            sidecar_available = bool(sidecar_path and sidecar_path.is_file())
            size_matches = bool(
                sidecar_available and sidecar_path.stat().st_size == int(sidecar.get("size_bytes", -1))
            )
            if not sidecar_available:
                payload_status = self._t("backup_payload_missing")
            elif not size_matches:
                payload_status = self._t("backup_payload_size_mismatch")
            else:
                payload_status = self._t("backup_payload_ready")
            sidecar_text = "\n" + self._t("backup_payload_preview").format(
                filename=sidecar_path.name if sidecar_path else str(sidecar.get("filename", "")),
                path=str(sidecar_path) if sidecar_path else "",
                size=int(sidecar.get("total_bytes", 0)) / (1024 ** 3),
                mods=self._t("yes") if sidecar.get("includes_mod_files") else self._t("no"),
                downloads=self._t("yes") if sidecar.get("includes_downloads") else self._t("no"),
                status=payload_status,
            )
        else:
            sidecar_text = "\n" + self._t("backup_payload_not_available")
        self.backup_preview_var.set(self._t("backup_preview_loaded").format(
            manager=manifest.get("manager", "?"), created=created,
            files=manifest.get("file_count", 0), size=int(manifest.get("total_bytes", 0)) / (1024 * 1024),
            roots=roots, mode=self._t(mode_key), selection=selection_text,
        ) + sidecar_text)
        self._update_restore_payload_controls()

    def _update_restore_payload_controls(self) -> None:
        manifest = self.loaded_backup_manifest or {}
        descriptor = manifest.get("additional_payloads") if isinstance(manifest, dict) else None
        sidecar_path = self._selected_backup_payload_archive_path() if isinstance(descriptor, dict) else None
        sidecar_available = bool(sidecar_path and sidecar_path.is_file())
        size_matches = bool(
            sidecar_available and sidecar_path.stat().st_size == int(descriptor.get("size_bytes", -1))
        ) if isinstance(descriptor, dict) else False
        payload_usable = sidecar_available and size_matches
        has_mods = bool(payload_usable and descriptor.get("includes_mod_files"))
        has_downloads = bool(payload_usable and descriptor.get("includes_downloads"))
        if getattr(self, "backup_payload_browse_button", None) is not None:
            self.backup_payload_browse_button.configure(
                state="normal" if isinstance(descriptor, dict) else "disabled"
            )
        if getattr(self, "backup_payload_archive_entry", None) is not None:
            self.backup_payload_archive_entry.configure(
                state="normal" if isinstance(descriptor, dict) else "disabled"
            )
        if getattr(self, "restore_mod_files_check", None) is not None:
            self.restore_mod_files_check.configure(state="normal" if has_mods else "disabled")
            if not has_mods:
                self.restore_mod_files_var.set(False)
        if getattr(self, "restore_downloads_check", None) is not None:
            self.restore_downloads_check.configure(state="normal" if has_downloads else "disabled")
            if not has_downloads:
                self.restore_downloads_var.set(False)

    def _load_backup_archive(self, silent: bool = False) -> None:
        """Validate a selected backup off the Tk thread (ZIP testzip can be large)."""
        if self._operation_in_progress():
            return
        archive = Path(self.backup_archive_var.get().strip().strip('"')).expanduser()
        if archive.suffix.casefold() != ".mvtbackup":
            self.loaded_backup_manifest = None
            self.loaded_backup_archive_path = None
            self.backup_payload_archive_var.set("")
            self.restore_mod_files_var.set(False)
            self.restore_downloads_var.set(False)
            self.backup_restore_button.configure(state="disabled")
            self._update_restore_payload_controls()
            self._refresh_backup_preview()
            if not silent:
                messagebox.showwarning(self._t("backup_error_title"), self._t("backup_main_file_required"))
            return
        self.backup_payload_archive_var.set("")
        if not archive.is_file():
            self.loaded_backup_manifest = None
            self.loaded_backup_archive_path = None
            self.backup_payload_archive_var.set("")
            self.restore_mod_files_var.set(False)
            self.restore_downloads_var.set(False)
            self.backup_restore_button.configure(state="disabled")
            self._update_restore_payload_controls()
            self._refresh_backup_preview()
            if not silent:
                messagebox.showwarning(self._t("backup_error_title"), self._t("backup_file_missing"))
            return

        self.loaded_backup_manifest = None
        self.loaded_backup_archive_path = None
        self.restore_mod_files_var.set(False)
        self.restore_downloads_var.set(False)
        self.backup_restore_button.configure(state="disabled")
        self._update_restore_payload_controls()
        self.worker_running = True
        self._active_busy_kind = "backup_inspect"
        self._set_busy(True, self._t("backup_loading_status"))
        threading.Thread(
            target=self._manager_backup_inspect_worker,
            args=(archive, silent),
            daemon=True,
            name="mvtb-backup-inspect",
        ).start()

    def _manager_backup_inspect_worker(self, archive: Path, silent: bool = False) -> None:
        try:
            manifest = inspect_manager_backup(archive)
            self.messages.put(("manager_backup_inspected", str(archive), manifest, silent, None))
        except Exception as exc:
            self.messages.put(("manager_backup_inspected", str(archive), None, silent, str(exc)))
        finally:
            self.messages.put(("manager_backup_worker_done",))

    def _start_manager_backup(self) -> None:
        if self._operation_in_progress():
            return
        manager = self.backup_manager_var.get().strip()
        root_text = self.backup_root_var.get().strip().strip('"')
        output_text = self.backup_output_dir_var.get().strip().strip('"')
        if not root_text or not output_text:
            messagebox.showerror(self._t("backup_error_title"), self._t("backup_root_missing"))
            return
        root = Path(root_text).expanduser()
        if manager == "Vortex":
            resolved = self._remember_vortex_user_data(root, origin="backup")
            root = resolved or resolve_vortex_user_data_folder(root)
            self.backup_root_var.set(str(root))
            self.backup_manager_paths["Vortex"] = str(root)
        output_dir = Path(output_text).expanduser()
        selection = {key: bool(variable.get()) for key, variable in self.backup_selection_vars.items()}
        include_mod_files = bool(selection.get("mod_files", False))
        include_downloads = bool(selection.get("downloads", False))
        if include_mod_files or include_downloads:
            warning = self._t("backup_full_confirm_message").format(manager=manager)
            if not messagebox.askyesno(self._t("backup_full_confirm_title"), warning):
                return

        # Process enumeration and the manager close prompt must not freeze Tk.
        self.worker_running = True
        self._active_busy_kind = "backup_create"
        self._set_busy(True, self._t("manager_close_checking"))

        def continue_after_manager_check(approved: list[str] | None) -> None:
            if approved is None:
                self._set_busy(False, self._t("manager_close_cancelled"))
                return
            threading.Thread(
                target=self._manager_backup_worker,
                args=("create", manager, root, output_dir, None, include_mod_files),
                kwargs={
                    "selection": selection,
                    "approved_managers": approved,
                    "vortex_executable": self._cleanup_vortex_executable() or None,
                },
                daemon=True,
                name="mvtb-manager-backup-create",
            ).start()

        request_manager_close_async(
            self, self._t, manager_names=(manager,), status_var=self.backup_status_var,
            on_complete=continue_after_manager_check,
        )

    def _start_manager_restore(self) -> None:
        if self._operation_in_progress():
            return
        archive = Path(self.backup_archive_var.get().strip().strip('"')).expanduser()
        manifest = self.loaded_backup_manifest
        if (manifest is None or self.loaded_backup_archive_path is None
                or self.loaded_backup_archive_path != archive.resolve()):
            # The Load/Validate action performs the full archive integrity scan
            # in a worker. Never run zipfile.testzip() on the UI thread.
            self._load_backup_archive()
            return

        restore_payload_archive = self._selected_backup_payload_archive_path()
        wants_payload = bool(self.restore_mod_files_var.get() or self.restore_downloads_var.get())
        if wants_payload:
            descriptor = manifest.get("additional_payloads") if isinstance(manifest, dict) else None
            if not isinstance(descriptor, dict) or restore_payload_archive is None:
                messagebox.showerror(self._t("backup_error_title"), self._t("backup_payload_missing"))
                return
            if restore_payload_archive.suffix.casefold() != ".zip" or restore_payload_archive.stat().st_size != int(descriptor.get("size_bytes", -1)):
                messagebox.showerror(self._t("backup_error_title"), self._t("backup_payload_size_mismatch"))
                return

        restore_overrides: dict[str, str] = {}
        restore_manager = str(manifest.get("manager", "?"))
        if restore_manager == "Vortex":
            self.backup_manager_var.set("Vortex")
            self._last_backup_manager = "Vortex"
            candidate = self.shared_vortex_user_data_path if self.shared_vortex_user_data_explicit else ""
            if candidate:
                normalized = resolve_vortex_user_data_folder(candidate)
                if is_vortex_user_data_folder(normalized):
                    restore_overrides["vortex_user_data"] = str(normalized)
                    self.shared_vortex_user_data_path = str(normalized)
                    self.shared_vortex_user_data_explicit = True
                    self.backup_manager_paths["Vortex"] = str(normalized)
                    self.backup_root_var.set(str(normalized))
            if "vortex_user_data" not in restore_overrides:
                primary = next((item for item in manifest.get("roots", [])
                                if str(item.get("id")) == "vortex_user_data"), None)
                if primary and primary.get("path"):
                    self.backup_root_var.set(str(expand_restore_path(primary["path"])))
        vortex_safety_root: Path | None = None
        if restore_manager == "Vortex":
            safety_root_text = restore_overrides.get("vortex_user_data")
            if not safety_root_text:
                primary = next((item for item in manifest.get("roots", [])
                                if str(item.get("id")) == "vortex_user_data"), None)
                if primary and primary.get("path"):
                    safety_root_text = str(expand_restore_path(primary["path"]))
            if safety_root_text:
                vortex_safety_root = Path(safety_root_text).expanduser()
        roots_list = []
        for item in manifest.get("roots", []):
            target_path = restore_overrides.get(str(item.get("id")), str(item.get("path")))
            note = " — mod data is not included; this folder will be left unchanged" if not item.get("payload_included", True) else ""
            roots_list.append(f"{item.get('label', item.get('id'))}: {target_path}{note}")
        roots = "\n".join(roots_list)
        restore_mode = self._t(
            "backup_mode_full" if manifest.get("backup_mode", "full") == "full" else "backup_mode_manager_state"
        )
        confirmation = self._t("backup_restore_confirm_message").format(
            manager=manifest.get("manager", "?"), roots=roots, mode=restore_mode,
        )
        if not messagebox.askyesno(self._t("backup_restore_confirm_title"), confirmation):
            return

        self.worker_running = True
        self._active_busy_kind = "backup_restore"
        self._set_busy(True, self._t("manager_close_checking"))

        def continue_after_manager_check(approved: list[str] | None) -> None:
            if approved is None:
                self._set_busy(False, self._t("manager_close_cancelled"))
                return
            threading.Thread(
                target=self._manager_backup_worker,
                args=("restore", restore_manager, vortex_safety_root, None, archive, False, restore_overrides),
                kwargs={
                    "approved_managers": approved,
                    "vortex_executable": self._cleanup_vortex_executable() or None,
                    "restore_mod_files": bool(self.restore_mod_files_var.get()),
                    "restore_downloads": bool(self.restore_downloads_var.get()),
                    "restore_payload_archive": restore_payload_archive,
                },
                daemon=True,
                name="mvtb-manager-backup-restore",
            ).start()

        request_manager_close_async(
            self, self._t, manager_names=(restore_manager,), status_var=self.backup_status_var,
            on_complete=continue_after_manager_check,
        )

    def _manager_backup_worker(
        self, operation: str, manager: str, root: Path | None,
        output_dir: Path | None, archive: Path | None, include_mod_files: bool = False,
        restore_overrides: dict[str, str] | None = None,
        *, selection: dict[str, bool] | None = None,
        approved_managers: list[str] | None = None,
        vortex_executable: str | Path | None = None,
        restore_mod_files: bool = False,
        restore_downloads: bool = False,
        restore_payload_archive: Path | None = None,
    ) -> None:
        context = None
        status = "success"
        try:
            context = start_run(
                Path(self.log_dir_var.get()).expanduser(),
                operation=f"manager-backup-{operation}",
                deferred_scan_logs=self._take_deferred_scan_logs(),
            )
            context.logger.addHandler(QueueLogHandler(self.messages))
            from .vortex_direct import close_running_mod_managers, ensure_mod_managers_closed
            if approved_managers:
                remaining = close_running_mod_managers(
                    manager_names=approved_managers, timeout=25.0, poll_interval=0.5,
                )
                if remaining:
                    names = ", ".join(remaining)
                    raise RuntimeError(
                        f"{names} is still running. Close it completely (including background/tray processes) and retry."
                    )
            # One final race-safe process check immediately before manager I/O.
            ensure_mod_managers_closed(manager_names=(manager,))
            if operation == "create":
                if root is None or output_dir is None:
                    raise ValueError("Backup source/output folder is missing.")
                if not root.is_dir():
                    raise FileNotFoundError(f"Selected manager root does not exist: {root}")
                output_dir.mkdir(parents=True, exist_ok=True)
                if manager == "Vortex":
                    state_database = root / "state.v2"
                    if not (state_database.is_dir() or state_database.is_file()):
                        raise FileNotFoundError(
                            f"Vortex --user-data folder does not contain a current state.v2 database: {root}"
                        )
                from .backup_manager import create_manager_backup, new_pre_transfer_backup_path
                destination = new_pre_transfer_backup_path(manager, directory=output_dir)
                context.logger.info(
                    "Creating %s manager backup using the Profile Transfer backup format: %s",
                    manager, destination,
                )
                result = create_manager_backup(
                    manager, root, destination, context.logger,
                    include_mod_files=include_mod_files,
                    include_downloads=bool((selection or {}).get("downloads", False)),
                    selection=selection,
                    require_live_vortex_state=(manager == "Vortex"),
                    vortex_executable=vortex_executable,
                )
                if manager == "Vortex":
                    # Profile Transfer always pairs the restorable .mvtbackup
                    # with a fresh, verified Vortex-native full-state JSON set.
                    # Keep the .mvtbackup usable if the optional native mirror
                    # cannot be persisted, but report that clearly as a warning.
                    try:
                        from .vortex_cli import create_bridge_vortex_cli_merge_preflight
                        from .vortex_direct import persist_vortex_state_backups
                        preflight = create_bridge_vortex_cli_merge_preflight(
                            root, output_dir, context.logger,
                            vortex_executable=vortex_executable,
                        )
                        if preflight is None:
                            warning = (
                                "The restorable .mvtbackup was created, but a fresh Vortex-native full-state JSON "
                                "backup could not be exported from state.v2. The .mvtbackup remains valid."
                            )
                            result.setdefault("warnings", []).append(warning)
                            context.logger.warning(warning)
                        else:
                            native_paths = persist_vortex_state_backups(
                                preflight, context.logger, bridge_backup_directory=output_dir,
                            )
                            result["vortex_state_backups"] = native_paths
                    except Exception as exc:
                        warning = (
                            "The restorable .mvtbackup was created, but saving the additional Vortex-native "
                            f"JSON backup failed: {exc}"
                        )
                        result.setdefault("warnings", []).append(warning)
                        context.logger.exception("Additional Vortex-native backup mirror failed")
                status = "completed_with_warnings" if result.get("warnings") else "success"
                self.messages.put(("manager_backup_done", result, str(context.run_dir)))
            elif operation == "restore":
                if archive is None:
                    raise ValueError("Backup archive is missing.")
                if manager == "Vortex" and root is not None:
                    # Match Profile Transfer's fresh Vortex-native safety copy
                    # when a live state.v2 exists. A brand-new/empty restore
                    # target has no prior manager state that needs a JSON copy.
                    state_database = root / "state.v2"
                    if state_database.is_file() or state_database.is_dir():
                        from .vortex_cli import create_bridge_vortex_cli_merge_preflight
                        from .vortex_direct import persist_vortex_state_backups
                        preflight = create_bridge_vortex_cli_merge_preflight(
                            root, default_backup_directory(), context.logger,
                            vortex_executable=vortex_executable,
                        )
                        if preflight is None:
                            raise RuntimeError(
                                "Could not create a fresh Vortex-native full-state safety backup. "
                                "Restore was stopped before replacing Vortex data."
                            )
                        persist_vortex_state_backups(preflight, context.logger)
                    else:
                        context.logger.warning(
                            "No current state.v2 was present at the restore target; "
                            "a native JSON pre-restore snapshot was not possible."
                        )
                if archive is None:
                    raise ValueError("Backup archive is missing.")
                result = restore_manager_backup(
                    archive, context.logger, create_safety_backup=True,
                    target_overrides=restore_overrides or None,
                    vortex_executable=vortex_executable,
                    restore_mod_files=restore_mod_files,
                    restore_downloads=restore_downloads,
                    payload_archive_path=restore_payload_archive,
                )
                self.messages.put(("manager_restore_done", result, str(context.run_dir)))
            else:
                raise ValueError(f"Unsupported backup operation: {operation}")
        except Exception as exc:
            status = "failed"
            if context:
                context.logger.exception("Manager backup operation failed: %s", exc)
            self.messages.put(("manager_backup_error" if operation == "create" else "manager_restore_error", str(exc)))
        finally:
            if context:
                finish_run(context, status)
            self.messages.put(("manager_backup_worker_done",))

    def _apply_language(self) -> None:
        self.title(f"{app_display_name()} v{APP_VERSION}")
        self._labels["language"].configure(text=self._t("language"))
        self.main_notebook.tab(self.info_page, text=self._t("tab_information"))
        self.main_notebook.tab(self.transfer_page, text=self._t("tab_profile_transfer"))
        self.main_notebook.tab(self.collection_page, text=self._t("tab_collection_transfer"))
        self.main_notebook.tab(self.backup_page, text=self._t("tab_backup_restore"))
        self.main_notebook.tab(self.skyrim_page, text=self._t("tab_skyrim_versions"))
        self.main_notebook.tab(self.cleanup_page, text=self._t("tab_cleanup"))
        if hasattr(self, "_info_labels"):
            for key, translation_key in (("title", "info_title"), ("intro", "info_intro"),
                                         ("features", "info_features_body"), ("pages", "info_pages_body"),
                                         ("storefront", "info_storefront_note"), ("dlc", "info_dlc_note"),
                                         ("scope", "info_support_note"), ("game_filter", "info_game_filter_label")):
                self._info_labels[key].configure(text=self._t(translation_key))
            for key in ("features_title", "pages_title", "games_title", "recommended_title"):
                self._info_labels[key].configure(text=self._t(f"info_{key}"))
            for column, translation_key in self.info_games_heading_keys.items():
                self.info_games_tree.heading(column, text=self._t(translation_key))
            for text_key, label in self._info_link_labels.items():
                label.configure(text=self._t(text_key))
            self._filter_info_game_rows()
        self._apply_backup_language()
        self._apply_cleanup_language()
        skyrim_panel = getattr(self, "skyrim_version_panel", None)
        if skyrim_panel is not None and skyrim_panel.winfo_exists():
            skyrim_panel.apply_language()
        transfer_panel = getattr(self, "transfer_panel", None)
        if transfer_panel is not None and transfer_panel.winfo_exists():
            transfer_panel.apply_language()
        collection_panel = getattr(self, "collection_panel", None)
        if collection_panel is not None and collection_panel.winfo_exists():
            collection_panel.apply_language()

    def _on_language_changed(self, _event: Any = None) -> None:
        self.language_code = self.language_display_to_code.get(self.language_var.get(), "en")
        set_language(self.language_code)
        self._apply_language()















    def _new_context(self, operation: str, log_root: Path):
        context = start_run(
            log_root, operation=operation,
            deferred_scan_logs=self._take_deferred_scan_logs(),
        )
        handler = QueueLogHandler(self.messages)
        context.logger.addHandler(handler)
        # Publish the run folder after the queue handler is attached so the
        # UI always learns where this operation's logs are stored.
        self.messages.put(("logdir", str(context.run_dir)))
        return context


    def _operation_in_progress(self) -> bool:
        transfer_panel = getattr(self, "transfer_panel", None)
        transfer_busy = bool(transfer_panel is not None and getattr(transfer_panel, "worker_running", False))
        collection_panel = getattr(self, "collection_panel", None)
        collection_busy = bool(collection_panel is not None and getattr(collection_panel, "worker_running", False))
        return bool(self.worker_running or transfer_busy or collection_busy)



    def _set_busy(self, busy: bool, status: str) -> None:
        """Update the active manager-backup controls and progress indicator."""
        self.worker_running = busy
        busy_kind = getattr(self, "_active_busy_kind", "")
        self.backup_status_var.set(status)

        if busy_kind == "backup_create":
            active_progress = self.backup_create_progress
        else:
            active_progress = self.backup_restore_progress

        for progress in (self.backup_create_progress, self.backup_restore_progress):
            progress.set_idle()
        if busy:
            active_progress.set_indeterminate(status)
        else:
            self._active_busy_kind = ""

        if self.backup_create_button is not None:
            self.backup_create_button.configure(state="disabled" if busy else "normal")
        if self.backup_restore_button is not None:
            self.backup_restore_button.configure(
                state="disabled" if busy or self.loaded_backup_manifest is None else "normal"
            )
        if self.backup_load_button is not None:
            self.backup_load_button.configure(state="disabled" if busy else "normal")



    def _drain_messages(self) -> None:
        try:
            while True:
                message = self.messages.get_nowait()
                kind = message[0]
                if kind == "logdir":
                    self.last_log_dir = Path(message[1])
                elif kind == "log":
                    if getattr(self, "cleanup_worker_running", False):
                        self._append_category_log(getattr(self, "cleanup_log_text", None), message[1], message[2])
                    elif getattr(self, "_active_busy_kind", "") in {"backup_create", "backup_restore", "backup_inspect"}:
                        self._append_category_log(getattr(self, "backup_log_text", None), message[1], message[2])
                elif kind == "cleanup_log":
                    self._append_category_log(self.cleanup_log_text, message[1], message[2])
                elif kind == "cleanup_progress":
                    _, phase, completed, total = message
                    self._set_cleanup_progress(str(phase), int(completed), int(total))
                elif kind == "cleanup_gamefolder_candidates_ready":
                    _, candidates = message
                    self.cleanup_gamefolder_detected_count = len(candidates)
                    self.cleanup_gamefolder_candidate_meta = {
                        os.path.normcase(str(item.get("path") or "")): dict(item)
                        for item in candidates if isinstance(item, dict) and item.get("path")
                    }
                    self.cleanup_gamefolder_label_to_path = {}
                    display_options: list[str] = []
                    detected_paths: list[str] = []
                    for item in candidates:
                        raw_path = str(item.get("path") or "")
                        if not raw_path:
                            continue
                        detected_paths.append(raw_path)
                        label = (
                            f"{item.get('game_name') or item.get('game_id')} "
                            f"[{str(item.get('variant') or '').upper()}] — "
                            f"{item.get('source') or 'detected'} — {raw_path}"
                        )
                        display_options.append(label)
                        self.cleanup_gamefolder_label_to_path[label] = raw_path
                    entry = self._cleanup_widgets.get("gamefolder_entry")
                    if entry is not None:
                        entry.configure(values=display_options)
                    current = self.cleanup_game_folder_var.get().strip().strip('"')
                    if not current and len(detected_paths) == 1:
                        self.cleanup_game_folder_var.set(detected_paths[0])
                        item = candidates[0]
                        self.cleanup_gamefolder_detection_status_var.set(self._t(
                            "cleanup_detected_path_selected", game=item.get("game_name", ""),
                            variant=item.get("variant", ""), source=item.get("source", "")
                        ))
                    elif not current and len(detected_paths) > 1:
                        self.cleanup_gamefolder_detection_status_var.set(self._t("cleanup_detected_path_multiple", count=len(detected_paths)))
                    elif current and os.path.normcase(current) in self.cleanup_gamefolder_candidate_meta:
                        item = self.cleanup_gamefolder_candidate_meta[os.path.normcase(current)]
                        self.cleanup_gamefolder_detection_status_var.set(self._t(
                            "cleanup_detected_path_selected", game=item.get("game_name", ""),
                            variant=item.get("variant", ""), source=item.get("source", "")
                        ))
                    elif not detected_paths:
                        self.cleanup_gamefolder_detection_status_var.set(self._t("cleanup_detected_path_none"))
                    else:
                        self.cleanup_gamefolder_detection_status_var.set(self._t("cleanup_detected_path_multiple", count=len(detected_paths)))
                elif kind == "cleanup_gamefolder_detection_error":
                    self.cleanup_gamefolder_detected_count = -1
                    self.cleanup_gamefolder_detection_status_var.set(self._t("cleanup_detected_path_failed"))
                    self._append_category_log(self.cleanup_log_text, "GAME FOLDER DETECTION: " + str(message[1]), logging.WARNING)
                elif kind == "cleanup_gamefolder_detection_done":
                    self.cleanup_gamefolder_detect_running = False
                    detect_button = self._cleanup_widgets.get("detect_gamefolder")
                    if detect_button is not None:
                        detect_button.configure(state="normal")
                    self.cleanup_gamefolder_detection_status_var.set(self._cleanup_gamefolder_detection_status())
                elif kind == "cleanup_games_ready":
                    _, games = message
                    self.cleanup_game_map = {}
                    labels = []
                    for game in games:
                        label = f"{game.get('name') or game.get('id')} [{game.get('id')}]"
                        labels.append(label)
                        self.cleanup_game_map[label] = str(game.get("id") or "")
                    self.cleanup_game_combo.configure(values=labels)
                    self.cleanup_game_var.set(labels[0] if labels else "")
                    self.cleanup_status_var.set(self._t("cleanup_games_loaded", count=len(games)))
                elif kind == "cleanup_preview_ready":
                    _, plan = message
                    if plan.get("_ui_selection_signature") != self._cleanup_selection_signature():
                        self._clear_cleanup_preview()
                        self.cleanup_status_var.set(self._t("cleanup_preview_stale"))
                        continue
                    plan.pop("_ui_selection_signature", None)
                    self.cleanup_plan = plan
                    self.cleanup_pending_signature = None
                    preview_keep = [*plan.get("keep", []), *plan.get("game_data_keep", [])]
                    preview_delete = [*plan.get("delete", []), *plan.get("game_data_delete", [])]
                    folder_plan = plan.get("game_folder_plan")
                    if folder_plan:
                        preview_keep += folder_plan["keep"]
                        preview_delete += folder_plan["delete"]
                    self.cleanup_preview_rows = {"keep": preview_keep, "delete": preview_delete}
                    self.cleanup_preview_pages = {"keep": 0, "delete": 0}
                    self.cleanup_preview_rendered_rows = 0
                    self.cleanup_preview_render_total = min(len(preview_keep), self.cleanup_preview_page_size) + min(len(preview_delete), self.cleanup_preview_page_size)
                    self.cleanup_preview_rendering = True
                    self._set_cleanup_progress("rendering", 0, self.cleanup_preview_render_total)
                    self._render_cleanup_tree_page("keep")
                    self._render_cleanup_tree_page("delete")
                    self.cleanup_preview_rendering = False
                    summary = plan.get("summary", {})
                    self._set_cleanup_progress("preview_ready", keep=summary.get("keep_count", len(preview_keep)), delete=summary.get("delete_count", len(preview_delete)))
                    preview_status = self._t("cleanup_preview_done", profiles=summary.get("profile_count", 0), keep=summary.get("keep_count", 0), delete=summary.get("delete_count", 0), paths=summary.get("path_count", 0))
                    if plan.get("manager") == "GameFolder":
                        detected = plan.get("gamefolder", {})
                        preview_status += " · " + self._t("cleanup_gamefolder_detected", game=plan.get("game_name"), variant=detected.get("variant", ""))
                    if folder_plan:
                        preview_status += f"\n{self._t('cleanup_gamefolder_path')} {folder_plan['root']}"
                    for key, text_key in (("checked_instances", "cleanup_checked_instances"),
                                          ("other_instances", "cleanup_other_instances")):
                        if plan.get(key):
                            preview_status += "\n" + self._t(text_key, instances="; ".join(plan[key]))
                    if not _cleanup_has_work(plan):
                        preview_status += "\n" + self._t("cleanup_nothing_to_delete")
                    warnings = plan.get("warnings", [])
                    if isinstance(warnings, str):
                        warnings = [warnings]
                    warning_lines = [str(value).strip() for value in warnings if str(value).strip()] if isinstance(warnings, (list, tuple)) else []
                    if warning_lines:
                        preview_status += "\n" + "\n".join(f"⚠ {value}" for value in warning_lines)
                    self.cleanup_status_var.set(preview_status)
                    self._update_cleanup_apply_state()
                elif kind == "cleanup_done":
                    _, result, plan = message
                    # Before the message box, so that it does not show the deleted entries behind it.
                    self._clear_cleanup_preview()
                    self.cleanup_status_var.set(self._t("cleanup_done_status"))
                    self._set_cleanup_progress("complete")
                    done_key = (
                        "cleanup_game_category_done_message" if plan.get("manager") == "Vortex" and plan.get("vortex_game_category")
                        else "cleanup_mo2_game_category_done_message" if plan.get("manager") == "MO2" and plan.get("mo2_game_category")
                        else "cleanup_archives_done_message" if plan.get("mode") == "not_installed"
                        else "cleanup_done_message"
                    )
                    deployment_status = str(plan.get("vortex_forget_game_deployment_status") or "unknown")
                    deployment_result_key = "cleanup_game_category_deployment_ready_result" if deployment_status == "ready" else "cleanup_game_category_deployment_skipped_result" if deployment_status.startswith("skipped_") else "cleanup_game_category_deployment_not_required_result"
                    details = self._t(done_key).format(
                        game=plan.get("game_name") or plan.get("game_id") or "",
                        mods=result.get("mo2_mod_folders_removed", 0) if plan.get("mo2_game_category") else result.get("mod_records", 0),
                        archives=result.get("archives_removed", 0),
                        paths=len(result.get("permanently_deleted_paths", [])) + len(result.get("trashed_paths", [])),
                        profiles=result.get("mo2_profiles_removed", 0) if plan.get("mo2_game_category") else result.get("profile_entries_removed", 0),
                        backup="", deployment_result=self._t(deployment_result_key),
                    )
                    if plan.get("game_folder_plan"):
                        details = self._t("cleanup_category_and_folder_done_message").format(
                            game=plan.get("game_name") or plan.get("game_id") or "",
                            paths=len(result.get("permanently_deleted_paths", [])),
                            folder=result["game_folder"], files=len(result["game_folder_trashed_paths"]),
                        )
                    messagebox.showinfo(self._t("cleanup_done_title"), details)
                    self._append_category_log(
                        self.cleanup_log_text,
                        f"CLEANUP COMPLETE: game={plan.get('game_id')} mods={result.get('mod_records')} archives={result.get('archives_removed', 0)} paths={len(result.get('permanently_deleted_paths', [])) + len(result.get('trashed_paths', []))} permanent_files={result.get('permanently_deleted_files', 0)}",
                    )
                    self._clear_cleanup_preview()
                elif kind == "cleanup_cancelled":
                    if message[2]:
                        self._clear_cleanup_preview()
                    self.cleanup_status_var.set(self._t("cleanup_cancelled_status"))
                    self._set_cleanup_progress("failed")
                    self._append_category_log(self.cleanup_log_text, "CLEANUP CANCELLED: " + str(message[1]), logging.WARNING)
                    messagebox.showwarning(self._t("cleanup_cancelled_title"), str(message[1]))
                elif kind == "cleanup_error":
                    if len(message) > 2 and message[2]:
                        self._clear_cleanup_preview()
                    self.cleanup_status_var.set(self._t("cleanup_failed_status"))
                    self._set_cleanup_progress("failed")
                    self._append_category_log(self.cleanup_log_text, "CLEANUP ERROR: " + str(message[1]), logging.ERROR)
                    handled, _closed = close_manager_from_guard_error(self, self._t, message[1], status_var=self.cleanup_status_var)
                    if not handled:
                        messagebox.showerror(self._t("cleanup_error_title"), message[1])
                elif kind == "cleanup_worker_done":
                    self.cleanup_worker_running = False
                    self.cleanup_preview_button.configure(state="normal")
                    self._update_cleanup_apply_state()
                elif kind == "manager_backup_inspected":
                    _, archive_path, manifest, silent, error = message
                    if error:
                        self.loaded_backup_manifest = None
                        self.loaded_backup_archive_path = None
                        self.backup_payload_archive_var.set("")
                        self.restore_mod_files_var.set(False)
                        self.restore_downloads_var.set(False)
                        self.backup_restore_button.configure(state="disabled")
                        self._update_restore_payload_controls()
                        self._refresh_backup_preview()
                        self.backup_status_var.set(self._t("backup_failed_status"))
                        self._append_category_log(self.backup_log_text, "BACKUP VALIDATION ERROR: " + error, logging.ERROR)
                        if not silent:
                            messagebox.showerror(self._t("backup_error_title"), error)
                    else:
                        self.loaded_backup_manifest = manifest
                        self.loaded_backup_archive_path = Path(archive_path).expanduser().resolve()
                        descriptor = manifest.get("additional_payloads") if isinstance(manifest, dict) else None
                        if isinstance(descriptor, dict):
                            candidate = self.loaded_backup_archive_path.parent / str(descriptor.get("filename") or "")
                            self.backup_payload_archive_var.set(str(candidate) if candidate.is_file() else "")
                        else:
                            self.backup_payload_archive_var.set("")
                        self._refresh_backup_preview()
                        self.backup_status_var.set(self._t("backup_loaded_status"))
                        self._append_category_log(self.backup_log_text, f"Validated manager backup archive: {archive_path}")
                elif kind == "manager_backup_done":
                    _, result, log_dir = message
                    self.backup_archive_var.set(result["path"])
                    self.loaded_backup_manifest = result
                    self.loaded_backup_archive_path = Path(result["path"]).expanduser().resolve()
                    descriptor = result.get("additional_payloads") if isinstance(result, dict) else None
                    if isinstance(descriptor, dict):
                        candidate = self.loaded_backup_archive_path.parent / str(descriptor.get("filename") or "")
                        self.backup_payload_archive_var.set(str(candidate) if candidate.is_file() else "")
                    else:
                        self.backup_payload_archive_var.set("")
                    self._refresh_backup_preview()
                    warnings = list(result.get("warnings") or [])
                    self.backup_status_var.set(self._t("backup_created_with_warnings_status") if warnings else self._t("backup_created_status"))
                    self._append_category_log(self.backup_log_text, f"MANAGER BACKUP CREATED: {result['path']}")
                    details = self._t("backup_create_success_message").format(
                        path=result["path"], files=result["file_count"], logs=log_dir,
                        mode=self._t("backup_mode_full" if result.get("backup_mode") == "full" else "backup_mode_manager_state"),
                    )
                    native_paths = result.get("vortex_state_backups")
                    if isinstance(native_paths, dict):
                        details += "\n\n" + self._t("backup_vortex_native_backups").format(
                            bridge=native_paths.get("bridge", ""),
                            vortex=native_paths.get("vortex_timestamped", ""),
                            manual=native_paths.get("vortex_manual", ""),
                        )
                    for warning in warnings:
                        details += "\n\n" + self._t("backup_vortex_native_backup_warning").format(warning=warning)
                        self._append_category_log(self.backup_log_text, "WARNING: " + warning, logging.WARNING)
                    messagebox.showinfo(self._t("backup_create_success_title"), details)
                elif kind == "manager_restore_done":
                    _, result, log_dir = message
                    self.backup_status_var.set(self._t("backup_restore_success_status"))
                    self._append_category_log(self.backup_log_text, f"MANAGER BACKUP RESTORED: {result['backup']}")
                    for root in result.get("restored_roots", []):
                        self._append_category_log(self.backup_log_text, f"RESTORED ROOT: {root}")
                    if result.get("safety_backup"):
                        self._append_category_log(self.backup_log_text, f"PRE-RESTORE SAFETY BACKUP: {result['safety_backup']}")
                    details = self._t("backup_restore_success_message").format(
                        roots="\n".join(result.get("restored_roots", [])),
                        safety=result.get("safety_backup") or self._t("backup_none"), logs=log_dir,
                    )
                    messagebox.showinfo(self._t("backup_restore_success_title"), details)
                elif kind in {"manager_backup_error", "manager_restore_error"}:
                    self.backup_status_var.set(self._t("backup_failed_status"))
                    label = "BACKUP ERROR: " if kind == "manager_backup_error" else "RESTORE ERROR: "
                    self._append_category_log(self.backup_log_text, label + str(message[1]), logging.ERROR)
                    handled, _closed = close_manager_from_guard_error(self, self._t, message[1], status_var=self.backup_status_var)
                    if not handled:
                        messagebox.showerror(self._t("backup_error_title"), message[1])
                elif kind == "manager_backup_worker_done":
                    self._set_busy(False, self.backup_status_var.get())
        except queue.Empty:
            pass
        self.after(120, self._drain_messages)

    def _on_close(self) -> None:
        if self.cleanup_worker_running:
            messagebox.showwarning(
                self._t("cleanup_warning_title"),
                self._t("cleanup_close_running"),
            )
            return
        transfer_busy = bool(
            getattr(self, "transfer_panel", None) is not None
            and self.transfer_panel.winfo_exists()
            and self.transfer_panel.worker_running
        )
        collection_panel = getattr(self, "collection_panel", None)
        collection_busy = bool(collection_panel is not None and collection_panel.winfo_exists()
                               and collection_panel.worker_running)
        skyrim_panel = getattr(self, "skyrim_version_panel", None)
        if skyrim_panel is not None and skyrim_panel.winfo_exists() and skyrim_panel.switch_running:
            messagebox.showwarning(
                self._t("skyrim_vm_title"), self._t("skyrim_vm_close_during_switch"),
            )
            return
        skyrim_busy = bool(skyrim_panel is not None and skyrim_panel.winfo_exists()
                           and skyrim_panel.worker_running)
        if (self.worker_running or transfer_busy or collection_busy or skyrim_busy) and not messagebox.askyesno(
            self._t("operation_running"), self._t("close_while_running")
        ):
            return
        self.destroy()


def main() -> int:
    configure_localization(_load_language_files(resource_root() / "languages"), "en")
    # Always re-check the dependency in this exact process. The status flag is
    # deliberately not trusted: it may have been inherited from a stale shell
    # environment or set by a launcher running a different Python executable.
    from .dependency_setup import (
        dependency_unavailable_message,
        ensure_plyvel_next_available,
    )

    available, diagnostic = ensure_plyvel_next_available()
    os.environ["MVTB_PLYVEL_NEXT_AVAILABLE"] = "1" if available else "0"
    try:
        log_path = _project_root() / "logs" / "dependency_setup.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        version_header = f"{app_display_name()} | Version: {APP_VERSION}\n\n"
        existing_log = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
        existing_log = redact_sensitive_text(existing_log)
        if not existing_log.startswith(version_header):
            log_path.write_text(version_header + existing_log, encoding="utf-8")
        with log_path.open("a", encoding="utf-8") as stream:
            stream.write(redact_sensitive_text(
                f"Python: {sys.executable}\nAvailable: {available}\n"
                f"{diagnostic}\n\n"
            ))
    except OSError:
        pass
    if not available:
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showwarning(
                _tr_source("Direct Vortex database support unavailable"),
                dependency_unavailable_message(diagnostic),
            )
            root.destroy()
        except Exception:
            print(dependency_unavailable_message(diagnostic))
    from .worker_runtime import keep_ui_responsive
    keep_ui_responsive()
    app = VortexTransferApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
