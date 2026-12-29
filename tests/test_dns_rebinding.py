"""fetch_public_url pins the resolved public IP and rechecks every redirect."""

import socket

import pytest

from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.rng.sources import fetch_public_url


def _info(ip: str, port: int = 443):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return [(family, socket.SOCK_STREAM, 6, "", (ip, port))]


class _Stream:
    def __init__(self, status_code=200, headers=None, body=b"ok"):
        self.status_code = status_code
        self.headers = headers or {}
        self._body = body

    def iter_bytes(self):
        yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _Client:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def stream(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": str(url), **kwargs})
        return self.handler(method, url, kwargs)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_fetch_connects_to_the_pinned_ip_with_original_host_and_sni(monkeypatch):
    lookups = {"n": 0}

    def resolve(host, port, timeout):
        lookups["n"] += 1
        assert host == "files.example"
        return _info("8.8.8.8", port)

    seen = {}

    def handler(method, url, kwargs):
        seen["url"] = str(url)
        seen["headers"] = kwargs.get("headers") or {}
        seen["extensions"] = kwargs.get("extensions") or {}
        return _Stream()

    client = _Client(handler)
    monkeypatch.setattr("publicpapers.checks.rng.sources._resolve", resolve)
    monkeypatch.setattr("publicpapers.checks.rng.sources.httpx.Client", lambda *a, **k: client)
    body = fetch_public_url("https://files.example/data.csv")
    assert body == b"ok"
    assert lookups["n"] == 1
    assert "8.8.8.8" in seen["url"]
    assert "files.example" not in seen["url"]
    assert seen["headers"]["Host"] == "files.example"
    assert seen["extensions"]["sni_hostname"] == "files.example"


def test_any_private_resolved_address_is_rejected(monkeypatch):
    def resolve(host, port, timeout):
        return _info("8.8.8.8", port) + _info("127.0.0.1", port)

    monkeypatch.setattr("publicpapers.checks.rng.sources._resolve", resolve)
    with pytest.raises(ExtractionError) as caught:
        fetch_public_url("https://files.example/data.csv")
    assert caught.value.code == "bad_file_url"


def test_redirect_hop_is_resolved_and_validated_again(monkeypatch):
    lookups = []

    def resolve(host, port, timeout):
        lookups.append(host)
        if host == "files.example":
            return _info("8.8.8.8", port)
        if host == "cdn.example":
            return _info("1.1.1.1", port)
        raise AssertionError(host)

    def handler(method, url, kwargs):
        if "8.8.8.8" in str(url):
            return _Stream(status_code=302, headers={"location": "https://cdn.example/data.csv"})
        return _Stream(body=b"redirected")

    client = _Client(handler)
    monkeypatch.setattr("publicpapers.checks.rng.sources._resolve", resolve)
    monkeypatch.setattr("publicpapers.checks.rng.sources.httpx.Client", lambda *a, **k: client)
    body = fetch_public_url("https://files.example/data.csv")
    assert body == b"redirected"
    assert lookups == ["files.example", "cdn.example"]
    assert "1.1.1.1" in client.calls[1]["url"]
    assert client.calls[1]["headers"]["Host"] == "cdn.example"
    assert client.calls[1]["extensions"]["sni_hostname"] == "cdn.example"


def test_redirect_to_a_private_address_is_rejected(monkeypatch):
    def resolve(host, port, timeout):
        if host == "files.example":
            return _info("8.8.8.8", port)
        return _info("10.0.0.8", port)

    def handler(method, url, kwargs):
        return _Stream(status_code=302, headers={"location": "https://internal.example/secret"})

    client = _Client(handler)
    monkeypatch.setattr("publicpapers.checks.rng.sources._resolve", resolve)
    monkeypatch.setattr("publicpapers.checks.rng.sources.httpx.Client", lambda *a, **k: client)
    with pytest.raises(ExtractionError) as caught:
        fetch_public_url("https://files.example/data.csv")
    assert caught.value.code == "bad_file_url"
    assert len(client.calls) == 1


def test_later_rebinding_lookup_is_not_used_for_the_connection(monkeypatch):
    lookups = {"n": 0}

    def resolve(host, port, timeout):
        lookups["n"] += 1
        if lookups["n"] == 1:
            return _info("8.8.8.8", port)
        return _info("127.0.0.1", port)

    def handler(method, url, kwargs):
        assert "8.8.8.8" in str(url)
        assert "127.0.0.1" not in str(url)
        return _Stream()

    client = _Client(handler)
    monkeypatch.setattr("publicpapers.checks.rng.sources._resolve", resolve)
    monkeypatch.setattr("publicpapers.checks.rng.sources.httpx.Client", lambda *a, **k: client)
    assert fetch_public_url("https://files.example/data.csv") == b"ok"
    assert lookups["n"] == 1
