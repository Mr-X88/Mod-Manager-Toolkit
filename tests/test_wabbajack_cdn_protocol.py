from __future__ import annotations

import gzip
import io
import json
from urllib.error import HTTPError

import pytest

from mo2_vortex_bridge import wabbajack as adapter


class FakeResponse:
    def __init__(self, data: bytes, content_type: str = "application/octet-stream", url: str = "") -> None:
        self._data = data
        self._read = False
        self.headers = {"Content-Type": content_type, "Content-Length": str(len(data))}
        self._url = url

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def geturl(self):
        return self._url

    def read(self, size: int = -1) -> bytes:
        if self._read:
            return b""
        self._read = True
        return self._data if size < 0 else self._data[:size]


def _build_cdn_payload():
    payload = b"A Dragonborn's Fate original Wabbajack list archive payload" * 3
    part_size = 29
    parts = []
    for index, offset in enumerate(range(0, len(payload), part_size)):
        data = payload[offset:offset + part_size]
        parts.append({
            "Index": index,
            "Offset": offset,
            "Size": len(data),
            "Hash": adapter.xxhash64_base64(data),
        })
    definition = {
        "OriginalFileName": "A Dragonborn's Fate.wabbajack",
        "Size": len(payload),
        "Hash": adapter.xxhash64_base64(payload),
        "Parts": parts,
        "ServerAssignedUniqueId": "5463f3af-6def-4032-b364-1d32731c1cfc",
    }
    return payload, definition, gzip.compress(json.dumps(definition).encode("utf-8"))


def _item(url: str, payload: bytes) -> dict:
    return {
        "title": "A Dragonborn's Fate",
        "links": {"download": url},
        "download_metadata": {
            "Hash": adapter.xxhash64_base64(payload),
            "Size": len(payload),
        },
    }


def _raise_http(request, code: int, body: bytes = b"temporary CDN error"):
    raise HTTPError(request.full_url, code, "CDN response", {}, io.BytesIO(body))


def test_download_original_list_uses_definition_and_numbered_parts(tmp_path, monkeypatch):
    payload, definition, compressed_definition = _build_cdn_payload()
    base_url = "https://authored-files.wabbajack.org/A Dragonborn's Fate.wabbajack_5463f3af"
    calls: list[str] = []
    parts = [payload[int(p["Offset"]):int(p["Offset"]) + int(p["Size"])] for p in definition["Parts"]]

    def fake_urlopen(request, timeout=90):
        calls.append(request.full_url)
        assert timeout == 90
        if request.full_url.endswith("/definition.json.gz"):
            return FakeResponse(compressed_definition, "application/gzip", request.full_url)
        tail = request.full_url.rsplit("/parts/", 1)[-1]
        index = int(tail)
        return FakeResponse(parts[index], "application/octet-stream", request.full_url)

    monkeypatch.setattr(adapter, "urlopen", fake_urlopen)
    progress = []
    destination = tmp_path / "A Dragonborn's Fate.wabbajack"
    result = adapter.download_original_list(
        _item(base_url, payload), destination,
        progress=lambda current, total, name: progress.append((current, total, name)),
    )

    assert destination.read_bytes() == payload
    assert result["sizeBytes"] == len(payload)
    assert result["wabbajackHash"] == adapter.xxhash64_base64(payload)
    assert result["cdnParts"] == len(parts)
    assert len(calls) == 1 + len(parts)
    assert calls[0] == (
        "https://authored-files.wabbajack.org/A%20Dragonborn%27s%20Fate.wabbajack_5463f3af/definition.json.gz"
    )
    assert all("/parts/" in call for call in calls[1:])
    assert calls[0].endswith("/definition.json.gz")
    assert progress[-1][0:2] == (len(payload), len(payload))
    assert not any("/A%20Dragonborn%27s%20Fate.wabbajack_5463f3af\'" in call for call in calls)


@pytest.mark.parametrize(("source_host", "expected_host"), [
    ("wabbajack.b-cdn.net", "authored-files.wabbajack.org"),
    ("wabbajack-mirror.b-cdn.net", "mirror.wabbajack.org"),
    ("wabbajack-patches.b-cdn.net", "patches.wabbajack.org"),
    ("wabbajacktest.b-cdn.net", "test-files.wabbajack.org"),
])
def test_download_original_list_remaps_wabbajack_bunny_cdn_hosts(
    tmp_path, monkeypatch, source_host, expected_host,
):
    payload, definition, compressed_definition = _build_cdn_payload()
    base_url = f"https://{source_host}/Example.wabbajack_legacy"
    requested = []
    parts = [payload[int(p["Offset"]):int(p["Offset"]) + int(p["Size"])] for p in definition["Parts"]]

    def fake_urlopen(request, timeout=90):
        requested.append(request)
        if request.full_url.endswith("/definition.json.gz"):
            return FakeResponse(compressed_definition, "application/gzip", request.full_url)
        index = int(request.full_url.rsplit("/parts/", 1)[-1])
        return FakeResponse(parts[index], url=request.full_url)

    monkeypatch.setattr(adapter, "urlopen", fake_urlopen)
    result = adapter.download_original_list(_item(base_url, payload), tmp_path / "Example.wabbajack")

    assert result["sizeBytes"] == len(payload)
    assert requested
    assert all(request.full_url.startswith(f"https://{expected_host}/") for request in requested)
    assert all(request.get_header("Host") == expected_host for request in requested)

def test_download_original_list_retries_definition_and_each_part_independently(tmp_path, monkeypatch):
    payload, definition, compressed_definition = _build_cdn_payload()
    base_url = "https://authored-files.wabbajack.org/retryable.wabbajack_uuid"
    attempts: dict[str, int] = {}
    requested = []
    parts = [payload[int(p["Offset"]):int(p["Offset"]) + int(p["Size"])] for p in definition["Parts"]]
    delays = []

    def fake_urlopen(request, timeout=90):
        url = request.full_url
        requested.append(url)
        attempts[url] = attempts.get(url, 0) + 1
        if url.endswith("/definition.json.gz"):
            if attempts[url] == 1:
                _raise_http(request, 503)
            return FakeResponse(compressed_definition, "application/gzip", url)
        index = int(url.rsplit("/parts/", 1)[-1])
        if index == 1 and attempts[url] == 1:
            _raise_http(request, 429)
        return FakeResponse(parts[index], url=url)

    monkeypatch.setattr(adapter, "urlopen", fake_urlopen)
    monkeypatch.setattr(adapter, "_wait_download_retry", lambda _event, seconds: delays.append(seconds))

    result = adapter.download_original_list(
        _item(base_url, payload), tmp_path / "retryable.wabbajack", retry_attempts=3,
    )

    definition_url = requested[0]
    part1_url = next(url for url in requested if url.endswith("/parts/1"))
    assert attempts[definition_url] == 2
    assert attempts[part1_url] == 2
    assert delays == [1.0, 1.0]
    assert result["wabbajackHash"] == adapter.xxhash64_base64(payload)


def test_download_original_list_does_not_retry_missing_definition(tmp_path, monkeypatch):
    base_url = "https://authored-files.wabbajack.org/missing.wabbajack_uuid"
    requests = []

    def fake_urlopen(request, timeout=90):
        requests.append(request.full_url)
        _raise_http(request, 404, b"not found")

    monkeypatch.setattr(adapter, "urlopen", fake_urlopen)
    monkeypatch.setattr(adapter, "_wait_download_retry", lambda *_args: pytest.fail("404 must not be retried"))

    with pytest.raises(ValueError, match="definition not found"):
        adapter.download_original_list(_item(base_url, b"irrelevant"), tmp_path / "missing.wabbajack")

    assert len(requests) == 1


def test_download_original_list_retries_corrupt_part_then_succeeds(tmp_path, monkeypatch):
    payload, definition, compressed_definition = _build_cdn_payload()
    base_url = "https://authored-files.wabbajack.org/corrupt-once.wabbajack_uuid"
    attempts: dict[int, int] = {}
    parts = [payload[int(p["Offset"]):int(p["Offset"]) + int(p["Size"])] for p in definition["Parts"]]

    def fake_urlopen(request, timeout=90):
        if request.full_url.endswith("/definition.json.gz"):
            return FakeResponse(compressed_definition, "application/gzip", request.full_url)
        index = int(request.full_url.rsplit("/parts/", 1)[-1])
        attempts[index] = attempts.get(index, 0) + 1
        data = parts[index]
        if index == 0 and attempts[index] == 1:
            data = b"!" * len(data)
        return FakeResponse(data, url=request.full_url)

    monkeypatch.setattr(adapter, "urlopen", fake_urlopen)
    monkeypatch.setattr(adapter, "_wait_download_retry", lambda *_args: None)

    result = adapter.download_original_list(
        _item(base_url, payload), tmp_path / "repaired.wabbajack", retry_attempts=2,
    )

    assert attempts[0] == 2
    assert result["wabbajackHash"] == adapter.xxhash64_base64(payload)


def test_download_original_list_rejects_part_gap_and_keeps_no_partial_output(tmp_path, monkeypatch):
    payload, definition, compressed_definition = _build_cdn_payload()
    definition["Parts"][0]["Offset"] = 1
    compressed_definition = gzip.compress(json.dumps(definition).encode("utf-8"))

    def fake_urlopen(request, timeout=90):
        assert request.full_url.endswith("/definition.json.gz")
        return FakeResponse(compressed_definition, "application/gzip", request.full_url)

    monkeypatch.setattr(adapter, "urlopen", fake_urlopen)
    destination = tmp_path / "invalid.wabbajack"

    with pytest.raises(ValueError, match="gap or overlap"):
        adapter.download_original_list(
            _item("https://authored-files.wabbajack.org/invalid.wabbajack_uuid", payload), destination,
        )

    assert not destination.exists()
    assert not destination.with_name(destination.name + ".part").exists()
