# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import inspect
import json
from pathlib import Path

from mo2_vortex_bridge.gui import VortexTransferApp


class _Var:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class _Widget:
    def __init__(self):
        self.options = {}

    def configure(self, **kwargs):
        self.options.update(kwargs)


def _app_for_payload_controls(main_backup: Path, sidecar: Path | None, *, includes_mods=True, includes_downloads=True):
    app = VortexTransferApp.__new__(VortexTransferApp)
    app.backup_payload_archive_var = _Var(str(sidecar) if sidecar else "")
    app.loaded_backup_archive_path = main_backup
    app.loaded_backup_manifest = {
        "additional_payloads": {
            "filename": "backup_mod-files.zip",
            "size_bytes": sidecar.stat().st_size if sidecar and sidecar.is_file() else 0,
            "includes_mod_files": includes_mods,
            "includes_downloads": includes_downloads,
        }
    }
    app.restore_mod_files_var = _Var(False)
    app.restore_downloads_var = _Var(False)
    app.restore_mod_files_check = _Widget()
    app.restore_downloads_check = _Widget()
    app.backup_payload_browse_button = _Widget()
    app.backup_payload_archive_entry = _Widget()
    return app


def test_main_backup_picker_only_offers_mvtbackup_and_rejects_zip_as_main_file():
    browse_source = inspect.getsource(VortexTransferApp._browse_backup_archive)
    load_source = inspect.getsource(VortexTransferApp._load_backup_archive)
    assert "*.mvtbackup" in browse_source
    assert "*.zip" not in browse_source
    assert 'archive.suffix.casefold() != ".mvtbackup"' in load_source


def test_additional_zip_has_its_own_picker_and_is_passed_to_restore():
    browse_source = inspect.getsource(VortexTransferApp._browse_backup_payload_archive)
    starter_source = inspect.getsource(VortexTransferApp._start_manager_restore)
    worker_source = inspect.getsource(VortexTransferApp._manager_backup_worker)
    assert "*.zip" in browse_source
    assert "payload_archive_path=restore_payload_archive" in worker_source
    assert '"restore_payload_archive": restore_payload_archive' in starter_source


def test_payload_path_uses_manual_choice_then_automatic_sibling_detection(tmp_path):
    main_backup = tmp_path / "backup.mvtbackup"
    main_backup.write_bytes(b"main")
    sibling = tmp_path / "backup_mod-files.zip"
    sibling.write_bytes(b"sidecar")

    app = VortexTransferApp.__new__(VortexTransferApp)
    app.backup_payload_archive_var = _Var("")
    app.loaded_backup_archive_path = main_backup
    app.loaded_backup_manifest = {"additional_payloads": {"filename": sibling.name}}
    assert app._selected_backup_payload_archive_path() == sibling.resolve()

    manual = tmp_path / "other-folder"
    manual.mkdir()
    external = manual / "renamed-payload.zip"
    external.write_bytes(b"external")
    app.backup_payload_archive_var.set(str(external))
    assert app._selected_backup_payload_archive_path() == external.resolve()


def test_payload_restore_controls_require_present_sidecar_with_matching_size(tmp_path):
    main_backup = tmp_path / "backup.mvtbackup"
    main_backup.write_bytes(b"main")
    sidecar = tmp_path / "backup_mod-files.zip"
    sidecar.write_bytes(b"payload")
    app = _app_for_payload_controls(main_backup, sidecar, includes_mods=True, includes_downloads=False)

    app._update_restore_payload_controls()
    assert app.restore_mod_files_check.options["state"] == "normal"
    assert app.restore_downloads_check.options["state"] == "disabled"
    assert app.backup_payload_browse_button.options["state"] == "normal"

    sidecar.write_bytes(b"wrong size")
    app._update_restore_payload_controls()
    assert app.restore_mod_files_check.options["state"] == "disabled"
    assert app.restore_mod_files_var.get() is False


def test_all_language_catalogues_have_clear_backup_sidecar_labels_and_no_default_notes():
    language_dir = Path(__file__).resolve().parents[1] / "languages"
    required = {
        "backup_file", "backup_payload_file", "backup_payload_file_help",
        "backup_choose_file", "backup_choose_payload_file", "backup_main_file_required",
        "backup_include_mod_files", "backup_include_downloads", "backup_restore_payload_group",
        "backup_restore_mod_files", "backup_restore_downloads", "backup_payload_not_available",
        "backup_payload_missing", "backup_payload_size_mismatch", "backup_payload_ready",
        "backup_payload_preview", "backup_restore_confirm_message",
    }
    import re
    forbidden = re.compile(
        r"off by default|default enabled|default disabled|disabled by default|enabled by default|"
        r"standardmäßig (?:deaktiviert|aktiviert)|standardmaessig (?:deaktiviert|aktiviert)",
        re.I,
    )
    catalogues = list(language_dir.glob("*.json"))
    assert len(catalogues) == 20
    for path in catalogues:
        data = json.loads(path.read_text(encoding="utf-8"))
        translations = data["translations"]
        assert required.issubset(translations.keys()), path.name
        restore_confirmation = translations["backup_restore_confirm_message"]
        # Untranslated locales deliberately retain a registered LONGTEXT token
        # until their human translation is completed. Do not treat that
        # placeholder as a malformed format string.
        if not restore_confirmation or restore_confirmation.startswith(("[[LONGTEXT_", "[[UITEXT_")):
            continue
        assert set(re.findall(r"{([A-Za-z_][A-Za-z0-9_]*)}", restore_confirmation)) == {"mode", "manager", "roots"}, path.name
        assert "additional ZIP" not in restore_confirmation or "selected" in restore_confirmation, path.name
        assert "Zusatz-ZIP" not in restore_confirmation or "auswähl" in restore_confirmation, path.name
        assert not re.search(r"existing mod files.*remain unchanged unless|Vorhandene Mod-Dateien.*bleiben unverändert, sofern", restore_confirmation, re.I), path.name
        for key, value in translations.items():
            if isinstance(value, str):
                assert not forbidden.search(value), f"{path.name}:{key}: {value}"


def test_backup_dialog_text_explains_main_and_sidecar_file_relationship():
    source = inspect.getsource(VortexTransferApp._build_backup_tab)
    assert 'backup_payload_file' in source
    assert 'backup_payload_file_help' in source
    assert 'backup_payload_browse_button' in source
