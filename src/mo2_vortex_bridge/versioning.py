"""Conservative version comparison shared by manager adapters.

Numeric dotted versions are compared as integer components so harmless zero
padding does not create false mismatches. Text tokens (beta, rc, letters,
custom labels, and date prefixes) are preserved and remain significant.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import re
from typing import Any

_NUMERIC_DOTTED = re.compile(r"^\s*[vV]?\s*\d+(?:\.\d+)*\s*$")
_VERSION_TOKENS = re.compile(r"\d+|[^\W\d_]+", re.UNICODE)
# Vortex may append this UI-only label to an otherwise ordinary version.
# It describes the mod type, not the mod release, so it must not affect matching.
_VORTEX_DEFAULT_SUFFIX = re.compile(r"\s*\(\s*default\s*\)\s*$", re.IGNORECASE)


def _numeric_key(value: str) -> tuple[int, ...]:
    parts = [int(part) for part in value.strip().lstrip("vV").split(".")]
    # Some managers persist a padded version namespace, for example
    # 0.0.1.43.0.0, while the source records 1.43. Restrict removal of leading
    # zero components to extended (4+) component strings so ordinary three-
    # part versions such as 0.0.1 retain their normal meaning.
    # Remove the padding at the end first: MO2 writes 0.5.25 as 0.5.25.0.
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    if len(parts) >= 4:
        while len(parts) > 1 and parts[0] == 0:
            parts.pop(0)
    return tuple(parts)


def _mixed_key(value: str) -> tuple[tuple[str, object], ...]:
    text = value.strip()
    if text[:1].casefold() == "v" and len(text) > 1 and text[1].isdigit():
        text = text[1:]
    tokens: list[tuple[str, object]] = []
    for token in _VERSION_TOKENS.findall(text):
        if token.isdigit():
            tokens.append(("n", int(token)))
        else:
            tokens.append(("t", token.casefold()))
    # Normalize only the initial dotted numeric version part. That allows a
    # padded numeric prefix with a suffix (0.0.1.43.0.0-beta2) to match its
    # shorter equivalent (1.43-beta2) without discarding that suffix.
    prefix: list[tuple[str, object]] = []
    suffix: list[tuple[str, object]] = []
    in_suffix = False
    for token in tokens:
        if token[0] == "t":
            in_suffix = True
        (suffix if in_suffix else prefix).append(token)
    while len(prefix) > 1 and prefix[-1] == ("n", 0):
        prefix.pop()
    if len(prefix) >= 4:
        while len(prefix) > 1 and prefix[0] == ("n", 0):
            prefix.pop(0)
    while len(suffix) > 1 and suffix[-1] == ("n", 0):
        suffix.pop()
    return tuple(prefix + suffix)


def version_key(value: Any) -> tuple[object, ...] | None:
    """Return a comparison key, or None for an empty/unusable value."""
    text = str(value or "").strip()
    if not text:
        return None
    # Ignore Vortex's display-only "(default)" suffix, while retaining the
    # actual release text and every other meaningful alphabetic suffix.
    text = _VORTEX_DEFAULT_SUFFIX.sub("", text).strip()
    if not text:
        return None
    if _NUMERIC_DOTTED.fullmatch(text):
        return ("numeric", _numeric_key(text))
    tokens = _mixed_key(text)
    return ("mixed", tokens) if tokens else None


def versions_equivalent(left: Any, right: Any) -> bool:
    """Compare versions while retaining meaningful alphabetic/text tokens.

    Missing versions are handled by callers because some matching strategies
    intentionally allow an unrecorded target version.
    """
    left_key = version_key(left)
    right_key = version_key(right)
    return left_key is not None and right_key is not None and left_key == right_key


def versions_compatible(left: Any, right: Any) -> bool:
    """Missing versions are allowed; two supplied versions must be equivalent."""
    left_text = str(left or "").strip()
    right_text = str(right or "").strip()
    return not (left_text and right_text) or versions_equivalent(left_text, right_text)
