from __future__ import annotations

import logging
import xml.etree.ElementTree as ET

import pytest

from mo2_vortex_bridge.fomod_xml import parse_fomod_xml_bytes


def test_parser_recovers_utf8_bytes_with_mismatched_utf16_declaration(caplog):
    xml = b'<?xml version="1.0" encoding="UTF-16"?><config><name>Caf\xc3\xa9</name></config>'

    with caplog.at_level(logging.INFO):
        root = parse_fomod_xml_bytes(xml, logger=logging.getLogger("test.fomod-xml"))

    assert root.findtext("name") == "Caf\u00e9"
    assert "XML encoding fallback" in caplog.text
    assert "used=utf-8-sig" in caplog.text


def test_parser_preserves_bom_declared_utf16_xml():
    xml = '<?xml version="1.0" encoding="UTF-16"?><config><name>Test</name></config>'.encode("utf-16")

    root = parse_fomod_xml_bytes(xml)

    assert root.findtext("name") == "Test"


def test_parser_rejects_doctype_and_entity_declarations():
    xml = b'<?xml version="1.0"?><!DOCTYPE config [<!ENTITY x "bad">]><config>&x;</config>'

    with pytest.raises(ValueError, match="forbidden DTD/entity"):
        parse_fomod_xml_bytes(xml)


def test_parser_does_not_mask_unrelated_malformed_xml():
    with pytest.raises(ET.ParseError):
        parse_fomod_xml_bytes(b"<config><installSteps></config>")
