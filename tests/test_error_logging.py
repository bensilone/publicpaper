"""Application 5xx and selected 503s emit one structured log line."""

import json
import logging

import httpx

from fastapi.testclient import TestClient

from tests.test_api import auth, make_user


def _error_lines(caplog) -> list[dict]:
    found = []
    for record in caplog.records:
        message = record.getMessage()
        if '"event":"application_error"' not in message and '"event": "application_error"' not in message:
            continue
        found.append(json.loads(message))
    return found


def test_upstream_unavailable_is_logged_without_token(client, caplog):
    make_user(client, "log-up")
    token = "dev:log-up"

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    client.app.state.http.close()
    client.app.state.http = httpx.Client(transport=httpx.MockTransport(handler), timeout=20.0)
    with caplog.at_level(logging.ERROR, logger="publicpapers"):
        response = client.post(
            "/api/intake",
            headers={"Authorization": f"Bearer {token}", "X-Dev-Github-Created-At": "2018-01-01T00:00:00+00:00", "X-Dev-Github-Id": "log-up"},
            json={"pmcid": "PMC999001"},
        )
    assert response.status_code == 503
    assert response.json()["error"] == "upstream_unavailable"
    lines = _error_lines(caplog)
    assert len(lines) == 1
    line = lines[0]
    assert line["error"] == "upstream_unavailable"
    assert line["route"] == "/api/intake"
    assert line["status"] == 503
    assert line["request_id"]
    assert line["latency_ms"] >= 0
    assert line["contributor"]
    dumped = json.dumps(line)
    assert token not in dumped
    assert "Bearer" not in dumped
    assert token not in caplog.text


def test_internal_error_logs_hashed_contributor(client, caplog, monkeypatch):
    make_user(client, "log-500")

    def boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("publicpapers.app.ingest_identifier", boom)
    quiet = TestClient(client.app, raise_server_exceptions=False)
    with caplog.at_level(logging.ERROR, logger="publicpapers"):
        response = quiet.post("/api/intake", headers=auth("log-500"), json={"pmcid": "PMC123"})
    assert response.status_code == 500
    lines = _error_lines(caplog)
    assert len(lines) == 1
    assert lines[0]["error"] == "internal_error"
    assert lines[0]["route"] == "/api/intake"
    assert lines[0]["contributor"]
    assert "dev:log-500" not in caplog.text
    assert "Bearer" not in json.dumps(lines[0])
