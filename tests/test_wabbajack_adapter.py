from __future__ import annotations

import base64
import struct
import subprocess
import sys

import pytest

from mo2_vortex_bridge.wabbajack import XXHash64, filter_gallery


def test_xxhash64_matches_reference_vectors() -> None:
    empty = XXHash64()
    assert empty.wabbajack_base64() == base64.b64encode(struct.pack("<Q", 0xEF46DB3751D8E999)).decode()
    single = XXHash64()
    single.update(b"a")
    assert single.wabbajack_base64() == base64.b64encode(struct.pack("<Q", 0xD24EC4F1A98C6E5B)).decode()


def test_xxhash64_streaming_matches_single_update() -> None:
    payload = (b"wabbajack-list-file" * 10000) + b"tail"
    one = XXHash64()
    one.update(payload)
    chunked = XXHash64()
    for offset in range(0, len(payload), 137):
        chunked.update(payload[offset:offset + 137])
    assert chunked.digest_int() == one.digest_int()


def test_filter_gallery_search_and_game() -> None:
    records = [
        {"title": "Skyrim Essentials", "author": "A", "game": "skyrimspecialedition", "tags": ["Vanilla"]},
        {"title": "Fallout Overhaul", "author": "B", "game": "fallout4", "tags": ["Survival"]},
    ]
    assert [item["title"] for item in filter_gallery(records, "essentials", "skyrimspecialedition")] == ["Skyrim Essentials"]
    assert filter_gallery(records, "essentials", "fallout4") == []


def test_verify_original_file_checks_wabbajack_hash_and_size(tmp_path) -> None:
    from mo2_vortex_bridge.wabbajack import verify_original_list

    payload = b"original wabbajack package payload" * 500
    path = tmp_path / "Example.wabbajack"
    path.write_bytes(payload)
    hasher = XXHash64()
    hasher.update(payload)
    item = {
        "links": {"download": "https://example.invalid/Example.wabbajack"},
        "download_metadata": {"Hash": hasher.wabbajack_base64(), "Size": len(payload)},
    }
    verified = verify_original_list(item, path)
    assert verified["sizeBytes"] == len(payload)
    assert verified["wabbajackHash"] == hasher.wabbajack_base64()
    assert len(verified["sha256"]) == 64

    path.write_bytes(payload + b"corrupt")
    import pytest
    with pytest.raises(ValueError, match="size mismatch"):
        verify_original_list(item, path)


def test_gallery_official_flag_matches_wabbajack_featured_namespace() -> None:
    from mo2_vortex_bridge.wabbajack import _normalize_gallery_item

    item = {
        "title": "Featured List", "game": "skyrimspecialedition",
        "links": {
            "machineURL": "featured_list",
            "download": "https://example.invalid/featured.wabbajack",
        },
        "download_metadata": {"Hash": "abc", "Size": 1},
    }
    normalized = _normalize_gallery_item(
        item, "SomeRepo", "https://raw.githubusercontent.com/example/repo/main/modlists.json",
        {"somerepo/featured_list"},
    )
    assert normalized is not None
    assert normalized["official"] is True
    assert normalized["namespacedName"] == "SomeRepo/featured_list"


def test_resolve_cli_in_official_release_zip_cli_subfolder(tmp_path, monkeypatch) -> None:
    from mo2_vortex_bridge.wabbajack import resolve_wabbajack_cli

    monkeypatch.setattr("mo2_vortex_bridge.wabbajack.shutil.which", lambda _name: None)
    release_root = tmp_path / "4.3.2.2"
    cli_folder = release_root / "cli"
    cli_folder.mkdir(parents=True)
    cli_exe = cli_folder / "wabbajack-cli.exe"
    cli_exe.write_bytes(b"not executed by this test")

    command, working_dir = resolve_wabbajack_cli(release_root)

    assert command == [str(cli_exe.resolve())]
    assert working_dir == cli_folder.resolve()


@pytest.fixture
def python_cli(monkeypatch) -> None:
    """Run the stand-in CLI, a Python script, on every platform.

    Windows cannot start a script that is only named .exe.
    """
    real_popen = subprocess.Popen
    monkeypatch.setattr(
        "mo2_vortex_bridge.wabbajack.subprocess.Popen",
        lambda command, **kwargs: real_popen([sys.executable, *command], **kwargs),
    )


def test_resolve_cli_does_not_run_gui_exe(tmp_path, monkeypatch) -> None:
    import pytest
    from mo2_vortex_bridge.wabbajack import resolve_wabbajack_cli

    monkeypatch.setattr("mo2_vortex_bridge.wabbajack.shutil.which", lambda _name: None)
    gui = tmp_path / "Wabbajack.exe"
    gui.write_bytes(b"GUI executable")

    with pytest.raises(FileNotFoundError, match="[Oo]fficial Wabbajack CLI"):
        resolve_wabbajack_cli(gui)


def test_official_cli_adapter_runs_install_command_and_detects_created_profile(tmp_path, python_cli) -> None:
    import os
    from mo2_vortex_bridge.wabbajack import run_official_installer

    cli = tmp_path / "wabbajack-cli.exe"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "output = pathlib.Path(args[args.index('--output') + 1])\n"
        "profile = output / 'profiles' / 'Default'\n"
        "profile.mkdir(parents=True, exist_ok=True)\n"
        "(profile / 'modlist.txt').write_text('+Example Mod\\n', encoding='utf-8')\n"
        "print('installer ready', flush=True)\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    source = tmp_path / "Example.wabbajack"
    source.write_bytes(b"not parsed by this adapter")
    install = tmp_path / "temporary-mo2"
    downloads = tmp_path / "downloads"
    progress: list[str] = []

    result = run_official_installer(
        cli, source, install, downloads, progress=progress.append,
    )

    assert result["profileName"] == "Default"
    assert result["modCountHint"] == 1
    assert (install / "profiles" / "Default" / "modlist.txt").is_file()
    assert any("installer ready" in line for line in progress)


def test_original_list_filename_uses_repository_namespace() -> None:
    from mo2_vortex_bridge.wabbajack import original_list_filename

    first = original_list_filename({
        "title": "Same Title", "repositoryName": "Repository A", "machineURL": "same_list",
        "namespacedName": "Repository A/same_list",
    })
    second = original_list_filename({
        "title": "Same Title", "repositoryName": "Repository B", "machineURL": "same_list",
        "namespacedName": "Repository B/same_list",
    })

    assert first != second
    assert first.endswith(".wabbajack") and second.endswith(".wabbajack")


def test_local_wabbajack_archive_reads_embedded_metadata(tmp_path) -> None:
    import json
    import zipfile
    from mo2_vortex_bridge.wabbajack import inspect_local_wabbajack_file

    source = tmp_path / "Local List.wabbajack"
    payload = {
        "Name": "Local Skyrim List",
        "Author": "Example Author",
        "Description": "A local test modlist",
        "Version": "1.2.3",
        "GameType": "SkyrimSpecialEdition",
        "ProfileName": "Main Profile",
        "Links": {"Readme": "https://example.invalid/readme"},
    }
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("modlist", json.dumps(payload))

    result = inspect_local_wabbajack_file(source)

    assert result["title"] == "Local Skyrim List"
    assert result["author"] == "Example Author"
    assert result["version"] == "1.2.3"
    assert result["game"] == "SkyrimSpecialEdition"
    assert result["profileName"] == "Main Profile"
    assert result["readme"] == "https://example.invalid/readme"
    assert result["embeddedMember"] == "modlist"
    assert result["metadataFound"] is True


def test_local_wabbajack_sidecar_metadata_overrides_embedded_fields(tmp_path) -> None:
    import json
    import zipfile
    from mo2_vortex_bridge.wabbajack import inspect_local_wabbajack_file

    source = tmp_path / "Local.wabbajack"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("modlist", json.dumps({"Name": "Embedded", "GameType": "skyrimse"}))
    source.with_suffix(".meta.json").write_text(
        json.dumps({"title": "Sidecar Title", "author": "Sidecar Author"}), encoding="utf-8",
    )

    result = inspect_local_wabbajack_file(source)

    assert result["title"] == "Sidecar Title"
    assert result["author"] == "Sidecar Author"
    assert result["game"] == "skyrimse"


def test_local_wabbajack_rejects_non_zip_archive(tmp_path) -> None:
    import pytest
    from mo2_vortex_bridge.wabbajack import inspect_local_wabbajack_file

    source = tmp_path / "broken.wabbajack"
    source.write_bytes(b"not a zip")
    with pytest.raises(ValueError, match="ZIP archive"):
        inspect_local_wabbajack_file(source)


def test_gallery_enriches_tag_status_and_search_index_data(tmp_path, monkeypatch) -> None:
    from mo2_vortex_bridge import wabbajack as adapter

    repo_url = "https://example.invalid/repository.json"
    record = {
        "title": "Status Rich List", "author": "Maintainer", "game": "skyrimspecialedition",
        "version": "2.0", "description": "Contains a hidden search term",
        "tags": ["Old Tag"],
        "links": {
            "machineURL": "status-list",
            "download": "https://example.invalid/status-list.wabbajack",
            "readme": "https://example.invalid/readme",
        },
        "download_metadata": {"Hash": "abc", "Size": 1024},
    }
    payloads = {
        adapter.REPOSITORIES_URL: {"Repository": repo_url},
        adapter.FEATURED_LISTS_URL: ["Repository/status-list"],
        repo_url: [record],
        adapter.ALLOWED_TAGS_URL: {"allowed_tags": ["Roleplay", "Overhaul"]},
        adapter.TAG_MAPPINGS_URL: {"mappings": {"old tag": "Roleplay"}},
        adapter.DISABLED_LISTS_URL: [],
        adapter.UNLISTED_LISTS_URL: [],
        adapter.UTILITY_LISTS_URL: [],
        adapter.CI_LISTS_URL: [],
        adapter.MODLIST_SUMMARY_URL: [
            {"machineURL": "Repository/status-list", "passed": 12, "failed": 2,
             "updating": 1, "mirrored": 3, "has_failures": True,
             "link": "reports/Repository/status-list/status.json",
             "report": "reports/Repository/status-list/status.md",
             "small_image": "https://example.invalid/small.webp"},
        ],
        adapter.SEARCH_INDEX_URL: {"deepindexedtoken": ["Repository/status-list"]},
    }
    monkeypatch.setattr(adapter, "_fetch_json", lambda url, **_kwargs: payloads[url])

    result = adapter.load_gallery(tmp_path / "gallery.json", force_refresh=True)
    item = next(value for value in result["lists"] if value["title"] == "Status Rich List")

    assert item["official"] is True
    assert item["tagsCanonical"] == ["Roleplay"]
    assert item["statusCounts"] == {
        "passed": 12, "failed": 2, "updating": 1, "mirrored": 3,
        "hasFailures": True, "missing": False,
    }
    assert item["healthStatus"] == "Issues"
    assert item["statusReportUrl"] == (
        "https://raw.githubusercontent.com/wabbajack-tools/mod-lists/master/reports/Repository/status-list/status.md"
    )
    assert item["statusJsonUrl"].endswith("/status.json")
    assert item["statusSmallImage"] == "https://example.invalid/small.webp"
    assert "deepindexedtoken" in item["searchIndexTerms"]
    assert adapter.filter_gallery(result["lists"], "deepindexedtoken") == [item]
    assert adapter.filter_gallery(result["lists"], status="Issues") == [item]
    assert adapter.filter_gallery(result["lists"], tag="roleplay") == [item]
    assert result["allowedTags"] == ["Roleplay", "Overhaul"]


def test_overlay_index_does_not_cross_match_duplicate_unqualified_machine_urls() -> None:
    from mo2_vortex_bridge.wabbajack import _make_overlay_index, _lookup_by_identity

    reports = [
        {"machineURL": "same-id", "repositoryName": "RepoA", "failed": 7},
        {"machineURL": "same-id", "repositoryName": "RepoB", "failed": 0},
    ]
    index = _make_overlay_index(reports)
    assert _lookup_by_identity(index, {
        "machineURL": "same-id", "repositoryName": "RepoA", "namespacedName": "RepoA/same-id",
    })["failed"] == 7
    assert _lookup_by_identity(index, {
        "machineURL": "same-id", "repositoryName": "RepoB", "namespacedName": "RepoB/same-id",
    })["failed"] == 0


def test_official_cli_requires_user_choice_when_multiple_profiles_are_ambiguous(tmp_path, python_cli) -> None:
    from mo2_vortex_bridge.wabbajack import run_official_installer

    cli = tmp_path / "wabbajack-cli.exe"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        "output = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
        "for name, mod in [('Small', '+One Mod'), ('Large', '+One\\n+Two\\n+Three')]:\n"
        " p = output / 'profiles' / name; p.mkdir(parents=True, exist_ok=True)\n"
        " (p / 'modlist.txt').write_text(mod + '\\\\n', encoding='utf-8')\n"
        "print('installer ready', flush=True)\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    source = tmp_path / "Example.wabbajack"
    source.write_bytes(b"dummy")

    result = run_official_installer(cli, source, tmp_path / "install", tmp_path / "downloads")

    assert result["profileName"] is None
    assert result["profileSelectionRequired"] is True
    assert {item["name"] for item in result["profileCandidates"]} == {"Small", "Large"}
    assert result["recommendedProfile"] == "Large"


def test_official_cli_uses_explicit_primary_profile_hint(tmp_path, python_cli) -> None:
    from mo2_vortex_bridge.wabbajack import run_official_installer

    cli = tmp_path / "wabbajack-cli.exe"
    cli.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        "output = pathlib.Path(sys.argv[sys.argv.index('--output') + 1])\n"
        "for name in ['Main', 'Alternative']:\n"
        " p = output / 'profiles' / name; p.mkdir(parents=True, exist_ok=True)\n"
        " (p / 'modlist.txt').write_text('+Mod\\n', encoding='utf-8')\n"
        "(output / 'profiles' / 'Main' / 'otherprofiles.txt').write_text('Alternative\\n', encoding='utf-8')\n"
        "print('installer ready', flush=True)\n",
        encoding="utf-8",
    )
    cli.chmod(0o755)
    source = tmp_path / "Example.wabbajack"
    source.write_bytes(b"dummy")

    result = run_official_installer(cli, source, tmp_path / "install", tmp_path / "downloads")

    assert result["profileName"] == "Main"
    assert result["profileSelectionRequired"] is False
    assert result["profileCandidates"][0]["primaryProfileHint"] is True


def test_gallery_exposes_disabled_unlisted_and_ci_as_distinct_catalogue_states() -> None:
    from mo2_vortex_bridge.wabbajack import _auxiliary_gallery_item, _enrich_gallery_record, _make_overlay_index

    disabled = _auxiliary_gallery_item({
        "title": "Disabled List", "links": {"machineURL": "disabled-list",
        "download": "https://example.invalid/list.wabbajack"},
        "download_metadata": {"Hash": "abc", "Size": 20},
    }, "disabled")
    unlisted = _auxiliary_gallery_item({
        "title": "Unlisted List", "links": {"machineURL": "unlisted-list",
        "download": "https://example.invalid/list.wabbajack"},
        "download_metadata": {"Hash": "abc", "Size": 20},
        "force_down": True,
    }, "unlisted")
    ci = _auxiliary_gallery_item({
        "title": "CI Test", "utility_list": True,
        "links": {"machineURL": "ci-test", "download": "https://example.invalid/test.wabbajack"},
        "download_metadata": {"Hash": "abc", "Size": 20},
    }, "ci")
    assert disabled is not None and unlisted is not None and ci is not None

    def enrich(record):
        return _enrich_gallery_record(
            record, status_index={}, disabled_index={}, unlisted_index={}, utility_index={},
            search_index={}, tag_mappings={}, allowed_tags=set(),
        )

    assert enrich(disabled)["catalogStatus"] == "disabled"
    assert enrich(disabled)["canInstall"] is False
    assert enrich(unlisted)["catalogStatus"] == "unlisted"
    assert enrich(unlisted)["canInstall"] is False
    assert enrich(ci)["catalogStatus"] == "ci"
    assert enrich(ci)["canInstall"] is False


def test_legacy_gallery_cache_is_refreshed_after_schema_change(tmp_path, monkeypatch) -> None:
    import json
    import time
    from mo2_vortex_bridge import wabbajack as adapter

    repo_url = "https://example.invalid/repository.json"
    fresh_record = {
        "title": "Fresh cache migration list", "game": "skyrimspecialedition",
        "links": {"machineURL": "fresh-list", "download": "https://example.invalid/fresh.wabbajack"},
        "download_metadata": {"Hash": "abc", "Size": 12},
    }
    payloads = {
        adapter.REPOSITORIES_URL: {"Repository": repo_url},
        adapter.FEATURED_LISTS_URL: [], repo_url: [fresh_record],
        adapter.ALLOWED_TAGS_URL: [], adapter.TAG_MAPPINGS_URL: {},
        adapter.DISABLED_LISTS_URL: [], adapter.UNLISTED_LISTS_URL: [],
        adapter.UTILITY_LISTS_URL: [], adapter.CI_LISTS_URL: [],
        adapter.MODLIST_SUMMARY_URL: [], adapter.SEARCH_INDEX_URL: {},
    }
    monkeypatch.setattr(adapter, "_fetch_json", lambda url, **_kwargs: payloads[url])
    cache = tmp_path / "gallery.json"
    cache.write_text(json.dumps({
        "savedAt": time.time(),
        "lists": [{"title": "Old v0.131 cache", "game": "unknown"}],
    }), encoding="utf-8")

    result = adapter.load_gallery(cache, force_refresh=False)

    assert result["fromCache"] is False
    assert [item["title"] for item in result["lists"]] == ["Fresh cache migration list"]
    stored = json.loads(cache.read_text(encoding="utf-8"))
    assert stored["cacheSchema"] == adapter._GALLERY_CACHE_SCHEMA_VERSION


def test_upstream_json_parser_accepts_trailing_commas_without_changing_strings(monkeypatch) -> None:
    import pytest
    from mo2_vortex_bridge import wabbajack as adapter

    raw = b'{"name": "text , } ]", "items": [1, 2,], "nested": {"enabled": true,},}'
    monkeypatch.setattr(adapter, "_fetch_bytes", lambda _url, **_kwargs: raw)

    assert adapter._fetch_json("https://example.invalid/catalogue.json") == {
        "name": "text , } ]", "items": [1, 2], "nested": {"enabled": True},
    }

    malformed = b'{"items": [1,, 2,],}'
    monkeypatch.setattr(adapter, "_fetch_bytes", lambda _url, **_kwargs: malformed)
    with pytest.raises(ValueError):
        adapter._fetch_json("https://example.invalid/broken.json")


def test_gallery_auxiliary_catalogue_identity_comparison_handles_tuple_keys(tmp_path, monkeypatch) -> None:
    from mo2_vortex_bridge import wabbajack as adapter

    repo_url = "https://example.invalid/repository.json"
    existing = {
        "title": "Repository List", "game": "skyrimspecialedition",
        "links": {
            "machineURL": "repository-list",
            "download": "https://example.invalid/repository-list.wabbajack",
        },
        "download_metadata": {"Hash": "abc", "Size": 12},
    }
    duplicate_disabled = {
        "title": "Repository List", "repositoryName": "Repository",
        "links": {"machineURL": "repository-list",
                  "download": "https://example.invalid/repository-list.wabbajack"},
    }
    catalogue_only_disabled = {
        "title": "Disabled Catalogue Only", "links": {"machineURL": "disabled-only"},
    }
    payloads = {
        adapter.REPOSITORIES_URL: {"Repository": repo_url},
        adapter.FEATURED_LISTS_URL: [],
        repo_url: [existing],
        adapter.ALLOWED_TAGS_URL: [],
        adapter.TAG_MAPPINGS_URL: {},
        adapter.DISABLED_LISTS_URL: [duplicate_disabled, catalogue_only_disabled],
        adapter.UNLISTED_LISTS_URL: [],
        adapter.UTILITY_LISTS_URL: [],
        adapter.CI_LISTS_URL: [],
        adapter.MODLIST_SUMMARY_URL: [],
        adapter.SEARCH_INDEX_URL: {},
    }
    monkeypatch.setattr(adapter, "_fetch_json", lambda url, **_kwargs: payloads[url])

    result = adapter.load_gallery(tmp_path / "gallery.json", force_refresh=True)

    titles = [item["title"] for item in result["lists"]]
    assert titles.count("Repository List") == 1
    assert titles.count("Disabled Catalogue Only") == 1
    disabled = next(item for item in result["lists"] if item["title"] == "Disabled Catalogue Only")
    assert disabled["catalogStatus"] == "disabled"
    assert disabled["canInstall"] is False


def test_download_original_list_percent_encodes_filename_url_and_verifies(tmp_path, monkeypatch) -> None:
    from mo2_vortex_bridge import wabbajack as adapter

    payload = b"verified original Wabbajack list"
    hasher = XXHash64()
    hasher.update(payload)
    requested: list[str] = []

    class FakeResponse:
        headers = {"Content-Length": str(len(payload))}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def geturl(self):
            return requested[-1]

        def read(self, _size=-1):
            nonlocal payload_remaining
            if not payload_remaining:
                return b""
            block = payload_remaining[:7]
            payload_remaining = payload_remaining[7:]
            return block

    payload_remaining = payload

    def fake_urlopen(request, timeout=60):
        requested.append(request.full_url)
        return FakeResponse()

    monkeypatch.setattr(adapter, "urlopen", fake_urlopen)
    url = "https://downloads.example.invalid/A Dragonborn's Fate.wabbajack_5463f3af-6def-4032-b364-1d32731c1cfc"
    item = {
        "links": {"download": url},
        "download_metadata": {"Hash": hasher.wabbajack_base64(), "Size": len(payload)},
    }
    destination = tmp_path / "A Dragonborn's Fate.wabbajack"

    result = adapter.download_original_list(item, destination)

    assert requested == [
        "https://downloads.example.invalid/A%20Dragonborn%27s%20Fate.wabbajack_5463f3af-6def-4032-b364-1d32731c1cfc"
    ]
    assert destination.read_bytes() == payload
    assert result["wabbajackHash"] == hasher.wabbajack_base64()


def test_url_encoder_preserves_existing_escapes_and_encodes_unicode_and_query_spaces() -> None:
    from mo2_vortex_bridge.wabbajack import _encode_url_for_request

    assert _encode_url_for_request(
        "https://example.invalid/Épreuve List.wabbajack?name=A Dragonborn's Fate&token=abc%2F123"
    ) == (
        "https://example.invalid/%C3%89preuve%20List.wabbajack"
        "?name=A%20Dragonborn%27s%20Fate&token=abc%2F123"
    )


def test_url_encoder_rejects_control_characters() -> None:
    import pytest
    from mo2_vortex_bridge.wabbajack import _encode_url_for_request

    with pytest.raises(ValueError, match="control character"):
        _encode_url_for_request("https://example.invalid/list.wabbajack\r\nX-Injected: yes")


def test_download_original_list_retries_short_direct_error_response(tmp_path, monkeypatch) -> None:
    from mo2_vortex_bridge import wabbajack as adapter

    payload = b"verified original Wabbajack bytes" * 32
    hasher = XXHash64()
    hasher.update(payload)
    calls: list[int] = []

    class FakeResponse:
        def __init__(self, data: bytes, content_type: str) -> None:
            self.remaining = data
            self.headers = {"Content-Type": content_type, "Content-Length": str(len(data))}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def geturl(self):
            return "https://downloads.example.invalid/Example.wabbajack_abcd"

        def read(self, size=-1):
            if not self.remaining:
                return b""
            block = self.remaining[:size]
            self.remaining = self.remaining[size:]
            return block

    def fake_urlopen(_request, timeout=90):
        calls.append(timeout)
        if len(calls) == 1:
            return FakeResponse(b"<html>temporary CDN error</html>", "text/html")
        return FakeResponse(payload, "application/octet-stream")

    monkeypatch.setattr(adapter, "urlopen", fake_urlopen)
    monkeypatch.setattr(adapter.time, "sleep", lambda _delay: None)
    item = {
        "links": {"download": "https://downloads.example.invalid/Example.wabbajack_abcd"},
        "download_metadata": {"Hash": hasher.wabbajack_base64(), "Size": len(payload)},
    }

    result = adapter.download_original_list(item, tmp_path / "Example.wabbajack", retry_attempts=2)

    assert len(calls) == 2
    assert (tmp_path / "Example.wabbajack").read_bytes() == payload
    assert result["sizeBytes"] == len(payload)


def test_download_original_list_reports_short_direct_error_body_after_retries(tmp_path, monkeypatch) -> None:
    import pytest
    from mo2_vortex_bridge import wabbajack as adapter

    short_body = b"<html><title>CDN object unavailable</title></html>"
    expected_payload = b"x" * 31611816
    hasher = XXHash64()
    hasher.update(expected_payload)
    calls: list[int] = []

    class FakeResponse:
        headers = {"Content-Type": "text/html", "Content-Length": str(len(short_body))}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def geturl(self):
            return "https://downloads.example.invalid/A%20Dragonborn%27s%20Fate.wabbajack_uuid"

        def read(self, size=-1):
            if calls[-1] > 0:
                data = short_body[:size]
                calls[-1] -= 1
                return data
            return b""

    def fake_urlopen(_request, timeout=90):
        calls.append(2)
        return FakeResponse()

    monkeypatch.setattr(adapter, "urlopen", fake_urlopen)
    monkeypatch.setattr(adapter.time, "sleep", lambda _delay: None)
    item = {
        "links": {"download": "https://downloads.example.invalid/A Dragonborn's Fate.wabbajack_uuid"},
        "download_metadata": {"Hash": hasher.wabbajack_base64(), "Size": 31611816},
    }

    with pytest.raises(ValueError, match="Downloaded size mismatch") as exc_info:
        adapter.download_original_list(item, tmp_path / "A Dragonborn's Fate.wabbajack", retry_attempts=2)

    assert "Content-Type=text/html" in str(exc_info.value)
    assert "CDN object unavailable" in str(exc_info.value)
    assert len(calls) == 2
    assert not (tmp_path / "A Dragonborn's Fate.wabbajack").exists()
    assert not (tmp_path / "A Dragonborn's Fate.wabbajack.part").exists()


def test_load_gallery_cache_is_offline_and_accepts_stale_snapshot(tmp_path, monkeypatch) -> None:
    import json
    import time
    from mo2_vortex_bridge import wabbajack as adapter

    cache = tmp_path / "gallery.json"
    cache.write_text(json.dumps({
        "cacheSchema": adapter._GALLERY_CACHE_SCHEMA_VERSION,
        "savedAt": time.time() - 9 * 60 * 60,
        "lists": [{"title": "Cached list", "repositoryUrl": "https://example.invalid/repo.json"}],
        "repositoryCount": 3,
        "allowedTags": ["Vanilla"],
        "tagMappings": {"old": "Vanilla"},
        "catalogCounts": {"available": 1},
    }), encoding="utf-8")

    def unexpected_network_call(*_args, **_kwargs):
        raise AssertionError("cache-only read must not contact the network")

    monkeypatch.setattr(adapter, "_fetch_json", unexpected_network_call)
    result = adapter.load_gallery_cache(cache)

    assert result["cacheMissing"] is False
    assert result["fromCache"] is True
    assert result["staleCache"] is True
    assert result["lists"][0]["title"] == "Cached list"
    assert result["tagMappings"] == {"old": "Vanilla"}


def test_refresh_gallery_item_fetches_only_selected_repository_and_updates_one_cache_record(tmp_path, monkeypatch) -> None:
    import json
    import time
    from mo2_vortex_bridge import wabbajack as adapter

    repo_url = "https://raw.githubusercontent.com/example/repo/main/modlists.json"
    old = {
        "title": "Example Pack v1", "author": "Old Author", "game": "skyrimspecialedition",
        "version": "1.0", "repositoryName": "ExampleRepo", "repositoryUrl": repo_url,
        "machineURL": "example_pack", "namespacedName": "ExampleRepo/example_pack",
        "official": True, "tags": ["Old Tag"], "tagsCanonical": ["Old Canonical"],
        "statusCounts": {"passed": 4, "failed": 0, "updating": 0, "mirrored": 0,
                          "hasFailures": False, "missing": False},
        "healthStatus": "Verified", "statusLabel": "Verified",
        "statusReportUrl": "https://example.invalid/report.md", "searchIndexTerms": ["extra term"],
        "links": {"machineURL": "example_pack", "download": "https://authored-files.wabbajack.org/old"},
        "download_metadata": {"Hash": "oldhash", "Size": 100},
    }
    untouched = {"title": "Other repository pack", "repositoryName": "OtherRepo", "namespacedName": "OtherRepo/other"}
    cache = tmp_path / "gallery.json"
    saved_at = time.time() - 3 * 60 * 60
    cache.write_text(json.dumps({
        "cacheSchema": adapter._GALLERY_CACHE_SCHEMA_VERSION, "savedAt": saved_at,
        "lists": [old, untouched], "repositoryCount": 2,
    }), encoding="utf-8")
    fetched: list[str] = []
    fresh_raw = {
        "title": "Example Pack v2", "author": "New Author", "game": "skyrimspecialedition",
        "version": "2.0", "tags": ["Old Tag"],
        "links": {"machineURL": "example_pack", "download": "https://authored-files.wabbajack.org/new"},
        "download_metadata": {"Hash": "newhash", "Size": 200},
    }

    def fetch(url, **_kwargs):
        fetched.append(url)
        return [fresh_raw]

    monkeypatch.setattr(adapter, "_fetch_json", fetch)

    result = adapter.refresh_gallery_item(
        old, cache_path=cache, tag_mappings={"old tag": "Vanilla"}, allowed_tags=["Vanilla"],
    )

    assert fetched == [repo_url]
    assert result["title"] == "Example Pack v2"
    assert result["version"] == "2.0"
    assert result["download_metadata"]["Size"] == 200
    assert result["tagsCanonical"] == ["Vanilla"]
    assert result["statusCounts"] == old["statusCounts"]
    assert result["statusReportUrl"] == old["statusReportUrl"]
    assert result["searchIndexTerms"] == old["searchIndexTerms"]
    stored = json.loads(cache.read_text(encoding="utf-8"))
    assert stored["savedAt"] == saved_at
    assert [item["title"] for item in stored["lists"]] == ["Example Pack v2", "Other repository pack"]


def test_opening_wabbajack_tab_uses_cache_only_and_never_starts_network_refresh() -> None:
    from mo2_vortex_bridge.collection_gui import CollectionTransferPanel

    class FakeButton:
        def winfo_manager(self):
            return "pack"

        def pack_forget(self):
            return None

        def pack(self, **_kwargs):
            return None

        def configure(self, **_kwargs):
            return None

    class FakeWorkflow:
        def __init__(self, selected):
            self.selected = selected

        def select(self):
            return self.selected

    class FakePanel:
        pass

    fake = FakePanel()
    fake.run_button = FakeButton()
    fake.workflow = FakeWorkflow("wabbajack-page")
    fake.export_page = object()
    fake.wabbajack_page = "wabbajack-page"
    fake.worker_running = False
    fake.wabbajack_gallery_loaded = False
    calls: list[str] = []
    fake._load_wabbajack_gallery_cache = lambda: calls.append("cache-only")
    fake._fit_workflow_to_selected_page = lambda: None
    fake._refresh_collections_matching_rows = lambda: None
    fake._render_collection_matching_rows = lambda: None
    fake._switch_import_mode = lambda mode: calls.append(mode)

    CollectionTransferPanel._on_workflow_tab_changed(fake)

    assert calls == ["wabbajack", "cache-only"]



def test_duplicate_embedded_modlist_members_are_rejected_by_both_read_paths(tmp_path) -> None:
    import json
    import warnings
    import zipfile
    import pytest
    from mo2_vortex_bridge.wabbajack import inspect_local_wabbajack_file, read_wabbajack_modlist_document

    source = tmp_path / "Duplicate ModList.wabbajack"
    with zipfile.ZipFile(source, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            archive.writestr("modlist", json.dumps({"Name": "First"}))
            archive.writestr("modlist", json.dumps({"Name": "Second"}))

    with pytest.raises(ValueError, match="ambiguous duplicate ModList members"):
        read_wabbajack_modlist_document(source)
    with pytest.raises(ValueError, match="ambiguous duplicate ModList members"):
        inspect_local_wabbajack_file(source)
