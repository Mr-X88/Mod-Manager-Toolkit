"""Privacy helpers for portable exports, backups, and diagnostic logs.

Only manager-required identifiers and relative paths should leave the source
installation.  Local paths are retained only where a backup needs them to
restore to the original location; well-known per-user roots are represented by
portable environment-variable tokens.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

_PATH_ENV_ORDER = ("APPDATA", "LOCALAPPDATA", "USERPROFILE", "PROGRAMDATA", "HOME")
_SENSITIVE_KEYS = {
    "username", "userid", "useremail", "email", "accountname", "accountid",
    "machineid", "deviceid", "hostname", "computername", "serialnumber",
    "macaddress", "access_token", "refreshtoken", "authorization", "cookie",
    "password", "secret", "apikey", "localpath", "sourcepath", "userdata",
    "userdatapath", "profilepath", "downloadpath", "installationpath",
    "sourceinstallationpath",
}


def _is_absolute_path_text(value: str) -> bool:
    text = value.strip().replace("\\", "/")
    return bool(
        re.match(r"^[A-Za-z]:/", text)
        or text.startswith("//")
        or text.startswith("/")
        or text.startswith("~/")
    )


def safe_relative_install_path(value: Any) -> str | None:
    """Keep only a safe relative source-mod folder reference.

    For legacy Vortex states that store an absolute path, only the final folder
    name is retained.  This keeps staging-folder matching useful without
    serializing a user's machine-specific directory.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("\\", "/")
    if _is_absolute_path_text(text):
        text = text.rstrip("/").rsplit("/", 1)[-1]
    parts = [part for part in text.split("/") if part not in {"", "."}]
    if not parts or any(part == ".." or ":" in part for part in parts):
        return None
    return "/".join(parts)


def sanitize_collection_value(value: Any, *, key: str = "", depth: int = 0) -> Any:
    """Copy JSON-like collection values while removing user/device secrets.

    Relative file selectors and rule semantics are preserved.  Absolute local
    paths and identity/secrets fields are omitted.  URLs retain their stable
    origin/path but lose credentials, query strings, and fragments.
    """
    if depth > 12:
        return None
    normalized_key = re.sub(r"[^a-z0-9]", "", str(key).casefold())
    if normalized_key == "localpath":
        # Vortex download rows require the archive basename. For relative
        # install/file selectors, retain the relative path because its folders
        # are semantically meaningful to file override records.
        if isinstance(value, str) and value.strip():
            text = value.strip().replace("\\", "/")
            if _is_absolute_path_text(text):
                return text.rstrip("/").rsplit("/", 1)[-1]
            parts = [part for part in text.split("/") if part not in {"", "."}]
            if parts and ".." not in parts:
                return "/".join(parts)
        return None
    if normalized_key in _SENSITIVE_KEYS or any(
        token in normalized_key for token in ("password", "secret", "token", "credential", "machineid", "deviceid")
    ):
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        text = value.strip()
        if normalized_key in {"author", "uploader", "createdby", "owner"}:
            return "Anonymous"
        if normalized_key in {"url", "sourceuri", "sourceurl", "homepage", "pictureurl", "website"} and text:
            try:
                parts = urlsplit(text)
                if parts.scheme and parts.netloc:
                    # Keep a stable hostname/port but strip user-info, query and fragment.
                    host = parts.hostname or ""
                    if parts.port:
                        host = f"{host}:{parts.port}"
                    return urlunsplit((parts.scheme, host, parts.path, "", ""))
            except ValueError:
                return None
        if text.casefold().startswith(("http://", "https://")):
            try:
                parts = urlsplit(text)
                if parts.scheme and parts.netloc:
                    host = parts.hostname or ""
                    if parts.port:
                        host = f"{host}:{parts.port}"
                    return urlunsplit((parts.scheme, host, parts.path, "", ""))
            except ValueError:
                return None
        if _is_absolute_path_text(text):
            # Relative file/path selectors are useful for rule semantics;
            # absolute local locations are not portable and may identify a user.
            return None
        return value
    if isinstance(value, list):
        return [cleaned for item in value
                if (cleaned := sanitize_collection_value(item, depth=depth + 1)) is not None]
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for child_key, child_value in value.items():
            if not isinstance(child_key, str):
                continue
            cleaned = sanitize_collection_value(child_value, key=child_key, depth=depth + 1)
            if cleaned is not None:
                result[child_key] = cleaned
        return result
    return None


def portable_restore_path(path: str | Path) -> str:
    """Replace well-known per-user roots with tokens in backup manifests."""
    resolved = Path(path).expanduser().resolve()
    candidates: list[tuple[int, str, Path]] = []
    for variable in _PATH_ENV_ORDER:
        raw = os.environ.get(variable)
        if not raw:
            continue
        try:
            base = Path(raw).expanduser().resolve()
            if resolved == base or base in resolved.parents:
                candidates.append((len(str(base)), variable, base))
        except OSError:
            continue
    if not candidates:
        return str(resolved)
    _length, variable, base = max(candidates)
    try:
        relative = resolved.relative_to(base)
    except ValueError:
        return str(resolved)
    suffix = relative.as_posix()
    return f"%{variable}%" + (f"\\{suffix.replace('/', chr(92))}" if suffix not in {"", "."} else "")


def expand_restore_path(value: str | Path) -> Path:
    """Expand portable backup path tokens on the machine performing restore."""
    text = str(value)

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        result = os.environ.get(name)
        if not result:
            raise ValueError(
                f"Backup uses the %{name}% path token, but this environment variable is not defined. "
                "Set it or choose a matching restore location before restoring."
            )
        return result

    expanded = re.sub(r"%([A-Za-z0-9_]+)%", replace, text)
    # Backup manifests use Windows separators for portability. On POSIX test
    # hosts, normalize them after token expansion so restore-path checks match
    # the current platform's Path semantics.
    if os.name != "nt":
        expanded = expanded.replace("\\", os.sep)
    return Path(os.path.expanduser(os.path.expandvars(expanded)))


# This filter runs for every log line and every value of a diagnostic report, which
# can be millions of calls per transfer. Patterns and user folders are prepared once.
_PATH_FIELD_NAMES = (
    "path", "folder", "directory", "root", "file", "executable", "staging",
    "downloads", "userdata", "user_data", "source", "target", "destination",
    "installation", "application", "backup", "profile", "game",
)
_PATH_FIELD = re.compile(
    r"(?i)(\b(?:" + "|".join(re.escape(name) for name in _PATH_FIELD_NAMES) +
    r")(?:[_-]?(?:path|dir|folder|root))?\s*[:=]\s*)"
    r"(?P<value>(?:[A-Z]:[\\/]|\\\\[^\\/\s]+[\\/][^\\/\s]+[\\/])"
    r".*?)(?=\s+[A-Za-z_][A-Za-z0-9_.-]*\s*=|[,;|)\]}]|$)"
)
_QUOTED_WINDOWS_PATH = re.compile(
    r"(?i)([\"'])(?:[A-Z]:[\\/]|\\\\[^\\/\s]+[\\/][^\\/\s]+[\\/])[^\"'\r\n]*?\1"
)
_BARE_WINDOWS_PATH = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:[A-Z]:[\\/]|\\\\[^\\/\s]+[\\/][^\\/\s]+[\\/])"
    r"[^\r\n,;|<>\"']*"
)
_QUOTED_POSIX_PATH = re.compile(r"([\"'])/(?:[^\"'\r\n]+)\1")
_SECRET_FIELD = re.compile(
    r"(?i)(\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|authorization|cookie|password|passwd|secret)\b[\"']?\s*[:=]\s*)(?P<value>\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_IDENTITY_FIELD = re.compile(
    r"(?i)(\b(?:username|user_name|user_id|windows_user|nexus_username|nexus_user_id|profile_name|profilename|profile_id|profile_guid|account_name|account_id|hostname|computername|machineid|deviceid|serialnumber|macaddress|email)\b[\"']?\s*[:=]\s*)(?P<value>\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)
_POSIX_PATH = re.compile(r"(?i)(?<![\w:/])/(?:home|Users|mnt|media|tmp|var|opt|workspace|root|srv|private|Volumes|run/user)/[^\s,;|<>\"']*")
_HOME_PATH = re.compile(r"(?i)(?<![\w])~/(?:[^\s,;|<>\"]*)")
_BEARER = re.compile(r"(?i)\bBearer\s+[^\s,;]+")
_URL_LOGIN = re.compile(r"(?i)(https?://)[^/@\s:]+(?::[^/@\s]+)?@")
_EMAIL = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
_URL_QUERY = re.compile(r"(?i)(https?://[^\s?#\"']+)\?[^\s#\"']*")
# Every pattern above except "Bearer ..." needs at least one of these characters.
_MAY_BE_SENSITIVE = re.compile(r"[:=/\\@]|bearer", re.IGNORECASE)


@lru_cache(maxsize=8)
def _user_root_patterns(values: tuple[str | None, ...]) -> tuple[tuple[re.Pattern[str], re.Pattern[str], str], ...]:
    """Resolve the user folders once per set of environment values."""
    replacements: list[tuple[str, str]] = []
    for variable, raw in zip(_PATH_ENV_ORDER, values):
        if raw:
            try:
                replacements.append((str(Path(raw).expanduser().resolve()), f"%{variable}%"))
            except OSError:
                pass
    return tuple(
        (
            re.compile(re.escape(root) + r"(?=$|[\\/\s:'\"])", re.IGNORECASE),
            re.compile(re.escape(root.rstrip("\\/")) + r"[\\/]+", re.IGNORECASE),
            token,
        )
        for root, token in sorted(replacements, key=lambda item: len(item[0]), reverse=True)
    )


def _redact_field_value(match: re.Match[str]) -> str:
    raw = match.group("value")
    if len(raw) >= 2 and raw[0] in {"\"", "'"} and raw[-1] == raw[0]:
        return match.group(1) + raw[0] + "<redacted>" + raw[0]
    return match.group(1) + "<redacted>"


def redact_sensitive_text(value: Any) -> str:
    """Remove machine-specific paths, account identifiers and secrets from text.

    This is used for logs, GUI log previews and copyable reports. Runtime paths
    remain unchanged inside the application; only diagnostic text is scrubbed.
    """
    text = str(value)
    if _MAY_BE_SENSITIVE.search(text) is None:
        return text

    separator = "\\" if os.name == "nt" else os.sep
    for root, root_with_separator, token in _user_root_patterns(tuple(map(os.environ.get, _PATH_ENV_ORDER))):
        text = root.sub(token, text)
        text = root_with_separator.sub(lambda _match, replacement=token + separator: replacement, text)

    cleaned_lines: list[str] = []
    for line in text.splitlines(keepends=True):
        ending = ""
        body = line
        if body.endswith("\r\n"):
            body, ending = body[:-2], "\r\n"
        elif body.endswith(("\n", "\r")):
            body, ending = body[:-1], body[-1:]

        body = _QUOTED_WINDOWS_PATH.sub('"<local-path>"', body)
        body = _QUOTED_POSIX_PATH.sub('"<local-path>"', body)
        body = _PATH_FIELD.sub(lambda match: match.group(1) + "<local-path>", body)
        body = _BARE_WINDOWS_PATH.sub("<local-path>", body)
        body = _POSIX_PATH.sub("<local-path>", body)
        body = _HOME_PATH.sub("<local-path>", body)
        body = _SECRET_FIELD.sub(_redact_field_value, body)
        body = _BEARER.sub("Bearer <redacted>", body)
        body = _URL_LOGIN.sub(r"\1<redacted>@", body)
        body = _IDENTITY_FIELD.sub(_redact_field_value, body)
        body = _EMAIL.sub("<email>", body)
        body = _URL_QUERY.sub(r"\1?<query-redacted>", body)
        cleaned_lines.append(body + ending)

    return "".join(cleaned_lines)


_DIAGNOSTIC_IDENTITY_KEYS = {
    "username", "userid", "useremail", "email", "accountname", "accountid",
    "windowsuser", "nexususername", "nexususerid", "nexusaccountname",
    "hostname", "computername", "machineid", "deviceid", "serialnumber",
    "macaddress", "profileid", "targetprofileid", "sourceprofileid",
    "password", "passwd", "secret", "apikey", "accesstoken",
    "refreshtoken", "authorization", "cookie",
}
_DIAGNOSTIC_PATH_KEY_PARTS = (
    "path", "directory", "folder", "executable", "userdata", "downloadroot",
    "stagingroot", "installationroot", "backuproot",
)


def sanitize_diagnostic_value(value: Any, *, key: str = "", depth: int = 0) -> Any:
    """Anonymize structured diagnostic JSON/CSV values without breaking structure.

    Personal account/device identifiers are replaced, absolute path fields are
    hidden, and free text is passed through the same redactor as log records.
    Mod names, game IDs, matching results and other transfer diagnostics remain
    available. This helper is for diagnostic artifacts, not restore manifests.
    """
    if depth > 24:
        return "<omitted>"
    normalized_key = re.sub(r"[^a-z0-9]", "", str(key).casefold())
    if (normalized_key in _DIAGNOSTIC_IDENTITY_KEYS
            or normalized_key.endswith(("profileid", "profileguid", "userid", "accountid"))
            or any(
        token in normalized_key
        for token in ("password", "passwd", "secret", "credential", "apikey", "accesstoken", "refreshtoken")
    )):
        return "<redacted>"
    if normalized_key in {"author", "uploader", "createdby", "ownername", "username", "profileowner"}:
        return "Anonymous"
    if normalized_key.endswith("profilename") or normalized_key in {"profilelabel", "selectedprofile"}:
        return "<profile>"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        text = value
        if any(part in normalized_key for part in _DIAGNOSTIC_PATH_KEY_PARTS) and _is_absolute_path_text(text):
            return "<local-path>"
        return redact_sensitive_text(text)
    if isinstance(value, list):
        return [sanitize_diagnostic_value(item, key=key, depth=depth + 1) for item in value]
    if isinstance(value, tuple):
        return [sanitize_diagnostic_value(item, key=key, depth=depth + 1) for item in value]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for child_key, child_value in value.items():
            if not isinstance(child_key, str):
                continue
            cleaned[child_key] = sanitize_diagnostic_value(
                child_value, key=child_key, depth=depth + 1
            )
        return cleaned
    return redact_sensitive_text(value)
