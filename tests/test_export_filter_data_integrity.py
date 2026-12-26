"""Regression tests: the export privacy filter must not break portable mod data."""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json

import pytest

from mo2_vortex_bridge.export_sanitization import _portable_url, sanitize_portable_collection_export
from mo2_vortex_bridge.plugin_order_adapters import (
    MORROWIND_ORDER_MEMBER, decode_morrowind_order_payload, encode_morrowind_order_payload,
)

INI = "profile-data/game-settings/Skyrim.ini"


@pytest.mark.parametrize("url", [
    "https://drive.google.com/uc?export=download&id=1AbC",
    "https://drive.google.com/file/d/1AbC/view?resourcekey=0-xyz",
    "https://www.loverslab.com/files/file/1-x/?do=download&r=99",
    "https://www.patreon.com/file?h=1&i=2",
    "https://mega.nz/file/abc#KEY",
    "https://mega.nz/#!abc!KEY",
    "https://github.com/a/b/archive.zip?ref=main",
    "https://example.com/get?name=a%20b&x=%C3%A4",
])
def test_download_links_stay_usable(url):
    assert _portable_url(url) == url


@pytest.mark.parametrize("url", [
    "https://bucket.s3.amazonaws.com/a.7z?X-Amz-Credential=abc&X-Amz-Date=1",
    "https://bucket.s3.amazonaws.com/a.7z?X-Amz-Signature=abc",
    "https://cdn.discordapp.com/a.7z?ex=1&is=2&hm=abc",
    "https://cf.nexuscdn.com/a.7z?md5=abc&expires=1&user_id=5",
    "https://example.com/a.7z?access_token=abc",
    "https://example.com/a.7z?user-token=abc",
    "https://example.com/a.7z?key=abc",
    "https://example.com/a.7z?next=https%3A%2F%2Fu%3Ap%40example.com%2F",
    "https://user:pass@example.com/a.7z?id=1",
    "https://192.168.0.2/a.7z?id=1",
])
def test_private_links_are_still_removed(url):
    assert _portable_url(url) is None


def test_personal_and_tracking_fields_are_dropped_from_a_public_link():
    assert _portable_url(
        "https://www.loverslab.com/files/file/1-x/?do=download&csrfKey=abc&user_id=5&utm_source=x"
        "&contact=me%40example.com&path=C%3A%5CUsers%5Cme#comments"
    ) == "https://www.loverslab.com/files/file/1-x/?do=download"
    assert _portable_url("https://drive.google.com/uc?id=1&at=session&authuser=0") == "https://drive.google.com/uc?id=1"


def test_mod_file_and_fomod_labels_are_unchanged():
    mod = {
        "id": "mod-token-pack", "name": "Password: Hidden Door", "source": {"type": "nexus"},
        "archive": {"fileName": "owner=player-12.7z"},
        "fomod": {
            "selections": [{"stepName": "Author: Main", "groupName": "Owner: Player",
                            "selectedPlugins": ["Author: Foo Edition", "Signature: Heavy"]}],
            "rawVortexChoices": {"options": [{"name": "Secret: One", "groups": [
                {"name": "Email: Style", "choices": [{"name": "Cookie: Blue", "idx": 0}]}]}]},
        },
    }
    rules = {"mod-token-pack": [{"type": "after"}]}
    safe, _files, _stats = sanitize_portable_collection_export(
        {"mods": [mod], "profiles": [], "extensions": {"vortexCollection": {"ruleMap": rules}}})
    assert safe["mods"] == [mod]
    assert safe["extensions"]["vortexCollection"]["ruleMap"] == rules


def test_free_text_and_personal_data_in_labels_are_still_redacted():
    safe, _files, _stats = sanitize_portable_collection_export({"profiles": [], "mods": [{
        "id": "m", "name": "Fix by me@example.com", "notes": "password: hunter2, owner: Alice",
        "fomod": {"selections": [{"groupName": "from C:\\Users\\alice\\x"}]},
    }]})
    text = json.dumps(safe)
    for private in ("me@example.com", "hunter2", "Alice", "alice"):
        assert private not in text


def test_game_ini_loses_private_lines_but_no_other_byte():
    keep = ("\ufeff[General]\r\nsLanguage=ENGLISH\r\nSLocalSavePath=Saves\\\r\nowner=5\r\n"
            "; Übergröße\r\nsTestFile1=\r\n").encode("utf-8")
    private = ("sPath=C:\\Users\\Jörg Name\\Saves\\\r\npassword=1234\r\nUserName=alice\r\n"
               "; mail me@example.com\r\n")
    for encoding in ("utf-8", "cp1252"):
        _safe, files, stats = sanitize_portable_collection_export(
            {"mods": [], "profiles": []}, {INI: keep + private.encode(encoding) + b"iLast=1"})
        assert files[INI] == keep + b"iLast=1"
        assert stats["gameSettingLinesRemoved"] == 4


def test_unchanged_members_keep_their_exact_bytes():
    data = {"notes.txt": "\ufeffabc\r\n".encode("utf-8")}
    assert sanitize_portable_collection_export({"mods": [], "profiles": []}, data)[1] == data


def test_morrowind_order_payload_survives():
    entries = [{"name": "Morrowind.esm", "enabled": True}, {"name": "Token Pack.esp", "enabled": False}]
    payload = encode_morrowind_order_payload(entries, source="mo2")
    _safe, files, _stats = sanitize_portable_collection_export(
        {"mods": [], "profiles": []}, {MORROWIND_ORDER_MEMBER: payload})
    assert (decode_morrowind_order_payload(files[MORROWIND_ORDER_MEMBER])["entries"]
            == decode_morrowind_order_payload(payload)["entries"])


def test_only_published_wabbajack_profile_names_are_kept():
    safe, _files, _stats = sanitize_portable_collection_export({
        "source": {"profileName": "Alice Local"}, "mods": [],
        "profiles": [{"id": "p", "name": "Extended", "settings": {"sourceProfileName": "Extended"},
                      "extensions": {"wabbajack": {"sourceProfileName": "Extended",
                                                   "sourceProfile": {"plugins": ["A.esp"]}}}}],
        "extensions": {"bridge": {"sourceProfile": "Alice Local", "sourceProfileName": "Alice Local"}},
    })
    profile = safe["profiles"][0]
    assert profile["settings"]["sourceProfileName"] == "Extended"
    assert profile["extensions"]["wabbajack"]["sourceProfile"] == {"plugins": ["A.esp"]}
    assert "Alice Local" not in json.dumps(safe)
