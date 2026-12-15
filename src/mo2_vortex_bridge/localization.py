# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import hashlib
import threading
from typing import Any

_LOCK = threading.RLock()
_CATALOGS: dict[str, dict[str, str]] = {"en": {}}
_LANGUAGE = "en"


def configure_localization(languages: dict[str, Any] | None = None, language_code: str = "en") -> None:
    """Install the loaded language catalogs for module-level worker messages."""
    global _CATALOGS, _LANGUAGE
    prepared: dict[str, dict[str, str]] = {"en": {}}
    for code, payload in (languages or {}).items():
        translations = payload.get("translations", {}) if isinstance(payload, dict) else {}
        if isinstance(translations, dict):
            prepared[str(code).casefold()] = {
                str(key): str(value) for key, value in translations.items()
            }
    with _LOCK:
        _CATALOGS = prepared
        _LANGUAGE = str(language_code or "en").casefold()


def set_language(language_code: str) -> None:
    """Change the active language used by worker and utility modules."""
    global _LANGUAGE
    with _LOCK:
        code = str(language_code or "en").casefold()
        _LANGUAGE = code if code in _CATALOGS else "en"


def translate_source_text(source_template: str, **values: Any) -> str:
    """Translate a legacy source-text template through the language catalogs.

    Keys are content-addressed so translating existing UI/worker messages does
    not require changing their runtime call signatures. English is the fallback
    for every language; German retains the original German source template.
    """
    source = str(source_template)
    key = "legacy_source_" + hashlib.sha1(source.encode("utf-8")).hexdigest()[:20]
    with _LOCK:
        fallback = _CATALOGS.get("en", {})
        current = _CATALOGS.get(_LANGUAGE, {})
        template = current.get(key, fallback.get(key, source))
    if values:
        try:
            return str(template).format(**values)
        except (KeyError, ValueError, IndexError):
            return str(template)
    return str(template)
