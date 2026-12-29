"""A DOI lookup rides out a brief refusal and still reports a real outage."""

import httpx
import pytest

from publicpapers.intake.fetch import UpstreamError
from publicpapers.resolver import CrossrefResolver

DOI = "10.1000/sleep"
TITLE = "Sleep and serotonin in healthy adults"


@pytest.fixture
def waits(monkeypatch):
    seen: list[float] = []
    monkeypatch.setattr("publicpapers.resolver.time.sleep", seen.append)
    monkeypatch.setattr("publicpapers.resolver.random.uniform", lambda low, high: low)
    return seen


def _found() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "message": {
                "DOI": DOI,
                "title": [TITLE],
                "author": [{"given": "A.", "family": "Prabhu"}],
                "issued": {"date-parts": [[2014]]},
            }
        },
    )


def _resolver(steps: list, calls: list[str]) -> CrossrefResolver:
    """Answer each request with the next step. The last step repeats."""

    def handler(request: httpx.Request) -> httpx.Response:
        step = steps[min(len(calls), len(steps) - 1)]
        calls.append(request.url.host)
        if isinstance(step, Exception):
            raise step
        return step

    return CrossrefResolver(
        "agents@publicpapers.io",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


@pytest.mark.parametrize(
    "refusal",
    [
        httpx.Response(429),
        httpx.Response(503),
        httpx.RemoteProtocolError("server disconnected"),
    ],
)
def test_brief_refusal_is_retried(waits, refusal):
    calls: list[str] = []
    work = _resolver([refusal, _found()], calls).resolve({"doi": DOI})
    assert work.found is True
    assert work.title == TITLE
    assert calls == ["api.crossref.org"] * 2
    assert waits == [1.0]


def test_lasting_refusal_is_an_outage_and_is_not_cached(waits):
    calls: list[str] = []
    resolver = _resolver([httpx.Response(429)] * 3 + [_found()], calls)
    with pytest.raises(UpstreamError):
        resolver.resolve({"doi": DOI})
    # OpenAlex answers only for a DOI that Crossref does not hold.
    assert calls == ["api.crossref.org"] * 3
    assert waits == [1.0, 2.0]
    assert resolver.resolve({"doi": DOI}).found is True


def test_short_retry_after_is_honored(waits):
    calls: list[str] = []
    steps = [httpx.Response(429, headers={"Retry-After": "4"}), _found()]
    assert _resolver(steps, calls).resolve({"doi": DOI}).found is True
    assert waits == [4.0]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(429, headers={"Retry-After": "60"}),
        httpx.Response(429, headers={"Retry-After": "Tue, 29 Dec 2026 12:00:00 GMT"}),
        httpx.Response(403),
        httpx.ReadTimeout("slow"),
    ],
)
def test_long_pause_block_and_timeout_are_not_retried(waits, answer):
    calls: list[str] = []
    with pytest.raises(UpstreamError):
        _resolver([answer], calls).resolve({"doi": DOI})
    assert len(calls) == 1
    assert waits == []


@pytest.mark.parametrize("refusal", [httpx.Response(503), httpx.ReadError("reset")])
def test_slow_refusal_is_not_retried(waits, monkeypatch, refusal):
    clock = iter([0.0, 9.5])
    monkeypatch.setattr("publicpapers.resolver.time.monotonic", lambda: next(clock))
    calls: list[str] = []
    with pytest.raises(UpstreamError):
        _resolver([refusal], calls).resolve({"doi": DOI})
    assert len(calls) == 1
    assert waits == []


def test_retry_delay_has_jitter(waits, monkeypatch):
    monkeypatch.setattr("publicpapers.resolver.random.uniform", lambda low, high: high)
    calls: list[str] = []
    assert _resolver([httpx.Response(503), _found()], calls).resolve({"doi": DOI}).found is True
    assert waits == [1.5]


def test_missing_doi_still_falls_back_to_openalex_without_waiting(waits):
    calls: list[str] = []
    work = _resolver([httpx.Response(404)], calls).resolve({"doi": DOI})
    assert work.found is False
    assert calls == ["api.crossref.org", "api.openalex.org"]
    assert waits == []
