"""Safe XML parsing helpers for FOMOD ModuleConfig.xml files."""
from __future__ import annotations

import codecs
import logging
import re
import xml.etree.ElementTree as ET
from typing import Any

_XML_DECLARATION_RE = re.compile(rb"^(?:\xef\xbb\xbf)?\s*<\?xml\b([^?]*)\?>", re.IGNORECASE)
_XML_ENCODING_RE = re.compile(rb"\bencoding\s*=\s*(['\"])([^'\"]+)\1", re.IGNORECASE)
_XML_DECLARATION_TEXT_RE = re.compile(r"^(\ufeff?\s*<\?xml\b[^?]*?)\s+encoding\s*=\s*(['\"]).*?\2", re.IGNORECASE)
_FORBIDDEN_XML_DECLARATION_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_FORBIDDEN_XML_DECLARATION_TEXT_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def _bom_or_byte_pattern_encoding(data: bytes) -> str | None:
    if data.startswith(codecs.BOM_UTF32_BE) or data.startswith(codecs.BOM_UTF32_LE):
        return "utf-32"
    if data.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if data.startswith(codecs.BOM_UTF16_BE) or data.startswith(codecs.BOM_UTF16_LE):
        return "utf-16"
    prefix = data[:4]
    if prefix == b"\x00<\x00?":
        return "utf-16-be"
    if prefix == b"<\x00?\x00":
        return "utf-16-le"
    if prefix == b"\x00\x00\x00<":
        return "utf-32-be"
    if prefix == b"<\x00\x00\x00":
        return "utf-32-le"
    return None


def _declared_xml_encoding(data: bytes) -> str | None:
    sample = data[:1024]
    # The declaration itself is ASCII-compatible in UTF-8/legacy single-byte XML.
    if sample.startswith(codecs.BOM_UTF8):
        sample = sample[len(codecs.BOM_UTF8):]
    match = _XML_DECLARATION_RE.match(sample)
    if not match:
        return None
    encoding = _XML_ENCODING_RE.search(match.group(1))
    if not encoding:
        return None
    try:
        return encoding.group(2).decode("ascii", "strict").strip()
    except UnicodeDecodeError:
        return None


def _without_encoding_declaration(text: str) -> str:
    """Remove only the XML declaration's encoding attribute after decoding.

    ElementTree accepts a Unicode string only when it does not still contain an
    encoding declaration: the bytes have already been decoded at this point.
    Version and standalone attributes are retained.
    """
    return _XML_DECLARATION_TEXT_RE.sub(r"\1", text, count=1)


def parse_fomod_xml_bytes(
    data: bytes | bytearray | memoryview,
    *,
    logger: logging.Logger | None = None,
    context: str = "FOMOD ModuleConfig.xml",
) -> ET.Element:
    """Parse bounded raw FOMOD XML while tolerating a mismatched XML encoding declaration.

    Archive bytes and their SHA-256 identity are never modified. The normal XML
    parser is always tried first. A fallback is used only for Expat's specific
    "encoding specified in XML declaration is incorrect" error. BOM/byte-pattern
    evidence wins; otherwise UTF-8 is preferred for ASCII-compatible XML, then
    the declared codec and common Windows legacy encodings are tried. DTD/entity
    declarations are rejected before either parsing path.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("FOMOD XML data must be bytes-like")
    raw = bytes(data)
    if not raw:
        raise ValueError("FOMOD ModuleConfig.xml is empty")
    if _FORBIDDEN_XML_DECLARATION_RE.search(raw):
        raise ValueError("FOMOD ModuleConfig.xml contains a forbidden DTD/entity declaration")
    scan_encoding = _bom_or_byte_pattern_encoding(raw) or "utf-8-sig"
    try:
        scan_text = raw.decode(scan_encoding, errors="strict")
    except (UnicodeDecodeError, LookupError):
        scan_text = ""
    if scan_text and _FORBIDDEN_XML_DECLARATION_TEXT_RE.search(scan_text):
        raise ValueError("FOMOD ModuleConfig.xml contains a forbidden DTD/entity declaration")
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        original_error = exc
        if "encoding specified in xml declaration is incorrect" not in str(exc).casefold():
            raise

    detected = _bom_or_byte_pattern_encoding(raw)
    declared = _declared_xml_encoding(raw)
    candidates: list[str] = []
    # A BOM or XML's mandated initial byte pattern is stronger evidence than a
    # possibly stale/mistyped encoding attribute.
    if detected:
        candidates.append(detected)
    else:
        # For an ASCII-compatible declaration, UTF-8 is the safe first fallback
        # for the common case of UTF-8 bytes mislabeled as UTF-16 (or similar).
        candidates.append("utf-8-sig")
    if declared:
        candidates.append(declared)
    candidates.extend(("utf-8-sig", "cp1252", "latin-1"))

    tried: set[str] = set()
    last_error: Exception = original_error
    for encoding in candidates:
        try:
            canonical = codecs.lookup(encoding).name
        except LookupError:
            continue
        if canonical in tried:
            continue
        tried.add(canonical)
        try:
            decoded = raw.decode(encoding, errors="strict")
        except (UnicodeDecodeError, LookupError) as exc:
            last_error = exc
            continue
        decoded = _without_encoding_declaration(decoded)
        try:
            root = ET.fromstring(decoded)
        except ET.ParseError as exc:
            last_error = exc
            continue
        if logger:
            logger.info(
                "Recovered %s with XML encoding fallback: detected=%s declared=%s used=%s; archive bytes and identity remain unchanged",
                context, detected or "none", declared or "none", encoding,
            )
        return root

    raise original_error from last_error
