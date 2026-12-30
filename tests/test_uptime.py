"""Uptime checker classification, percentages, and the public page."""

from datetime import datetime, timedelta, timezone

from publicpapers.models import UptimeCheck
from publicpapers.service import new_id
from publicpapers.uptime.classify import (
    ProbeResult,
    classify_probe,
    combine_site_state,
)
from publicpapers.uptime.summary import reset_uptime_cache, uptime_percent, write_snapshot
from publicpapers.uptime.sites import SITES


def _probe(state, status=200, ms=120, error=None, retryable=False):
    return ProbeResult(state, status, ms, error, retryable)


def test_classify_up_slow_5xx_timeout_403_and_challenge():
    up = classify_probe(status_code=200, response_ms=180, error_type=None, body=b"<html>ok</html>")
    assert up.state == "up"
    slow = classify_probe(status_code=200, response_ms=6200, error_type=None, body=b"<html>ok</html>")
    assert slow.state == "slow"
    fail = classify_probe(status_code=503, response_ms=90, error_type=None, body=b"unavailable")
    assert fail.state == "fail"
    assert fail.error_type == "http_5xx"
    assert fail.retryable
    timeout = classify_probe(status_code=None, response_ms=12000, error_type="timeout")
    assert timeout.state == "fail"
    assert timeout.error_type == "timeout"
    blocked = classify_probe(status_code=403, response_ms=80, error_type=None, body=b"forbidden")
    assert blocked.state == "blocked"
    challenge = classify_probe(
        status_code=200,
        response_ms=70,
        error_type=None,
        headers={"cf-mitigated": "challenge"},
        body=b"<html>Just a moment...</html>",
    )
    assert challenge.state == "blocked"
    assert challenge.error_type == "challenge"


def test_site_states_from_two_urls():
    assert combine_site_state(_probe("up"), _probe("up")) == "up"
    assert combine_site_state(_probe("slow"), _probe("up")) == "degraded"
    assert combine_site_state(_probe("up"), _probe("fail", 503, 40, "http_5xx")) == "degraded"
    assert combine_site_state(_probe("fail", None, 10, "timeout"), _probe("fail", None, 10, "timeout")) == "down"
    assert combine_site_state(_probe("blocked", 403, 20, "http_403"), _probe("blocked", 429, 20, "http_429")) == "reachable"
    assert combine_site_state(_probe("up"), _probe("blocked", 403, 20, "http_403")) == "degraded"
    missing = classify_probe(status_code=404, response_ms=40, error_type=None, body=b"missing")
    assert missing.state == "unknown"
    assert combine_site_state(_probe("up"), missing) == "up"
    assert combine_site_state(_probe("fail", None, 10, "timeout"), missing) == "down"
    robots = _probe("up")
    assert combine_site_state(_probe("blocked", 403, 20, "http_403"), _probe("blocked", 403, 20, "http_403"), (robots,)) == "reachable"
    api = ProbeResult("up", 200, 40, None, False, b'{"hitCount":1}')
    assert combine_site_state(_probe("blocked", 403, 20, "http_403"), _probe("blocked", 403, 20, "http_403"), (robots,), api) == "up"
    bad_api = ProbeResult("up", 200, 40, None, False, b"<html>cdn</html>")
    assert combine_site_state(_probe("blocked", 403, 20, "http_403"), _probe("blocked", 403, 20, "http_403"), (robots,), bad_api) == "reachable"


def test_uptime_percent_excludes_blocked():
    assert uptime_percent(["up", "up", "down", "blocked"]) == 66.67
    assert uptime_percent(["blocked", "blocked"]) is None
    assert uptime_percent(["up", "degraded", "unknown"]) == 100.0
    assert uptime_percent(["down", "down"]) == 0.0


def _add_round(session, site_id, checked_at, site_state, home_state="up", article_state="up"):
    round_id = new_id()
    for role, state in (("home", home_state), ("article", article_state)):
        session.add(
            UptimeCheck(
                id=new_id(),
                round_id=round_id,
                checked_at=checked_at,
                site_id=site_id,
                url=f"https://example.test/{site_id}/{role}",
                url_role=role,
                state=state,
                site_state=site_state,
                http_status=200 if state == "up" else 503,
                response_ms=140,
                error_type=None if state == "up" else "http_5xx",
            )
        )


def test_empty_uptime_page_and_json(client):
    page = client.get("/uptime")
    assert page.status_code == 200
    assert "Research site uptime" in page.text
    assert "No checks have been recorded yet." in page.text
    assert "us-east1" in page.text
    assert "Reachable means the checker could not read a real page" in page.text
    assert "7-day" in page.text
    assert "30-day" in page.text
    assert 'property="og:title"' in page.text
    assert 'name="twitter:card"' in page.text
    assert "Nature" in page.text
    assert "Suggest a site to monitor" in page.text
    assert "Apress" in page.text
    assert "Reachable or unknown" in page.text
    assert "Harvard FAS Research Computing" in page.text
    assert "Rubin Observatory" in page.text
    payload = client.get("/api/uptime")
    assert payload.status_code == 200
    data = payload.json()
    assert data["counts"]["sites"] == len(SITES)
    assert data["counts"]["unknown"] == len(SITES)
    assert data["check_region"] == "us-east1"
    assert "public" in payload.headers.get("cache-control", "")


def test_populated_uptime_page_and_json(client):
    session = client.app.state.Session()
    now = datetime(2026, 12, 30, 17, 0, tzinfo=timezone.utc)
    try:
        _add_round(session, "nature", now - timedelta(hours=2), "down", "down", "down")
        _add_round(session, "nature", now - timedelta(hours=1), "down", "down", "down")
        _add_round(session, "nature", now, "up")
        _add_round(session, "arxiv", now, "degraded", "up", "degraded")
        _add_round(session, "ieee", now, "blocked", "blocked", "blocked")
        _add_round(session, "zenodo", now, "up")
        session.flush()
        write_snapshot(session, now=now)
        session.commit()
    finally:
        session.close()
    reset_uptime_cache()
    page = client.get("/uptime")
    assert page.status_code == 200
    assert "Degraded" in page.text
    assert "Nature" in page.text
    assert "chip-uptime-down" in page.text or "chip-uptime-degraded" in page.text
    assert "uptime-row" in page.text
    assert "uptime-metrics" not in page.text
    assert "Last checked" in page.text
    data = client.get("/api/uptime").json()
    nature = next(item for item in data["sites"] if item["id"] == "nature")
    ieee = next(item for item in data["sites"] if item["id"] == "ieee")
    arxiv = next(item for item in data["sites"] if item["id"] == "arxiv")
    assert nature["state"] == "up"
    assert nature["uptime_24h"] == 33.33
    assert ieee["state"] == "blocked"
    assert ieee["uptime_24h"] is None
    assert arxiv["state"] == "degraded"
    assert data["attention"][0]["id"] == "arxiv"
    assert data["last_checked_et"]
    assert "ET" in data["last_checked_et"] or "EST" in data["last_checked_et"] or "EDT" in data["last_checked_et"]


def test_uptime_is_unlisted(client):
    home = client.get("/")
    sitemap = client.get("/sitemap.xml")
    page = client.get("/uptime")
    assert page.status_code == 200
    assert 'href="/uptime"' not in home.text
    assert "/uptime" not in sitemap.text
    nav = home.text.split('<nav id="site-nav"', 1)[1].split("</nav>", 1)[0]
    assert "/uptime" not in nav
    assert 'href="/status"' not in page.text


def test_check_round_records_mocked_probes(client):
    from publicpapers.uptime.check import run_check_round
    from publicpapers.uptime.sites import Site

    sites = (
        Site("nature", "Nature", "Springer Nature", "Springer Nature", "https://www.nature.com/", "https://www.nature.com/a"),
        Site("arxiv", "arXiv", "arXiv", "Preprints and indexes", "https://arxiv.org/", "https://arxiv.org/abs/1"),
    )

    def probe(url: str) -> ProbeResult:
        if "nature.com/a" in url:
            return classify_probe(status_code=503, response_ms=40, error_type=None)
        if "arxiv.org" in url:
            return classify_probe(status_code=403, response_ms=30, error_type=None, body=b"no")
        return classify_probe(status_code=200, response_ms=110, error_type=None, body=b"ok")

    session = client.app.state.Session()
    try:
        result = run_check_round(session, probe=probe, sites=sites, workers=2)
    finally:
        session.close()
    reset_uptime_cache()
    assert result["sites"] == 2
    data = client.get("/api/uptime").json()
    nature = next(item for item in data["sites"] if item["id"] == "nature")
    arxiv = next(item for item in data["sites"] if item["id"] == "arxiv")
    assert nature["state"] == "degraded"
    assert arxiv["state"] == "reachable"


def test_catalog_includes_requested_sites():
    from publicpapers.uptime.sites import GROUPS, site_by_id

    wanted = {
        "nature": "Springer Nature",
        "springer-link": "Springer Nature",
        "biomedcentral": "Springer Nature",
        "palgrave": "Springer Nature",
        "apress": "Springer Nature",
        "dataverse": "Data repositories",
        "harvard-fas-rc": "Universities and research computing",
        "harvard-fas-rc-docs": "Universities and research computing",
        "cmu-datashop": "Universities and research computing",
        "rubin-rsp": "Observatories and astronomy",
        "rubin-observatory": "Observatories and astronomy",
        "nrao-public": "Observatories and astronomy",
        "nrao-science": "Observatories and astronomy",
        "nrao-data": "Observatories and astronomy",
        "alma": "Observatories and astronomy",
        "alma-eso": "Observatories and astronomy",
        "alma-nao": "Observatories and astronomy",
        "green-bank": "Observatories and astronomy",
        "ads": "Observatories and astronomy",
        "irsa": "Observatories and astronomy",
        "eso-archive": "Observatories and astronomy",
        "mast": "Observatories and astronomy",
        "cern-cds": "Preprints and indexes",
        "inspire-hep": "Preprints and indexes",
        "hal": "Preprints and indexes",
        "scielo": "Preprints and indexes",
        "jstage": "Preprints and indexes",
        "scienceopen": "Preprints and indexes",
        "mendeley": "Preprints and indexes",
        "researchgate": "Preprints and indexes",
        "google-scholar": "Preprints and indexes",
        "uniprot": "Data repositories",
        "ensembl": "Data repositories",
        "embl-ebi": "Data repositories",
        "nasa-earthdata": "Data repositories",
        "noaa-ncei": "Data repositories",
        "data-gov": "Data repositories",
    }
    for site_id, group in wanted.items():
        site = site_by_id(site_id)
        assert site is not None, site_id
        assert site.group == group
        assert site.homepage.startswith("https://")
        assert site.article.startswith("https://")
    assert "Universities and research computing" in GROUPS
    assert "Observatories and astronomy" in GROUPS
    assert site_by_id("springer-link").name == "Springer Nature Link"
    assert site_by_id("scientific-american").article.endswith("introducing-21-ways-covid-changed-the-world/")
    assert site_by_id("hal").article == "https://hal.science/hal-02990241"
    assert site_by_id("degruyter").article.startswith("https://www.degruyterbrill.com/")
    assert site_by_id("figshare").health == "https://api.figshare.com/v2/articles?page_size=1"
    assert site_by_id("harvard-fas-rc").homepage == "https://rc.fas.harvard.edu/"
    assert site_by_id("harvard-fas-rc-docs").homepage == "https://docs.rc.fas.harvard.edu/"
    assert site_by_id("cmu-datashop").homepage == "https://pslcdatashop.web.cmu.edu/"
    assert site_by_id("rubin-rsp").homepage == "https://data.lsst.cloud/"


def test_suggestion_url_validation():
    from publicpapers.service import ApiError
    from publicpapers.uptime.suggest import validate_suggestion_url

    assert validate_suggestion_url(" https://example.edu/data ") == "https://example.edu/data"
    assert validate_suggestion_url("http://example.edu/") == "http://example.edu/"
    for bad in (
        "",
        "ftp://example.edu/",
        "https://localhost/admin",
        "https://127.0.0.1/",
        "https://192.168.0.8/",
        "https://user:pass@example.edu/",
        "https://intranet/",
        "https://example.edu/" + ("a" * 2100),
    ):
        try:
            validate_suggestion_url(bad)
        except ApiError as exc:
            assert exc.status == 400
        else:
            raise AssertionError(bad)


def test_suggestion_form_and_json_store_hash_not_raw_ip(client):
    from sqlalchemy import select

    from publicpapers.models import UptimeSuggestion
    from publicpapers.uptime.sites import SITES
    from publicpapers.uptime.suggest import hash_client_ip

    page = client.post(
        "/uptime/suggest",
        data={"url": "https://example.edu/library", "name": "Example Library", "note": "Public catalog"},
        follow_redirects=False,
    )
    assert page.status_code == 303
    assert page.headers["location"] == "/uptime?thanks=1"
    thanks = client.get("/uptime?thanks=1")
    assert thanks.status_code == 200
    assert "Thanks. A person will review this suggestion." in thanks.text
    assert "Send suggestion" not in thanks.text

    posted = client.post(
        "/api/uptime/suggestions",
        json={"url": "https://example.org/archive", "name": "Archive"},
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["ok"] is True
    assert posted.json()["stored"] is True
    assert "not added" in posted.json()["message"]

    session = client.app.state.Session()
    try:
        rows = session.scalars(select(UptimeSuggestion).order_by(UptimeSuggestion.created_at.asc())).all()
        assert len(rows) == 2
        secret = client.app.state.settings.secret_key
        expected = hash_client_ip("testclient", secret)
        for row in rows:
            assert row.status == "pending"
            assert row.ip_hash == expected
            assert "testclient" not in row.ip_hash
            assert row.ip_hash != "testclient"
        assert rows[0].url == "https://example.edu/library"
        assert rows[0].name == "Example Library"
    finally:
        session.close()

    catalog_ids = {site.id for site in SITES}
    summary = client.get("/api/uptime").json()
    assert {item["id"] for item in summary["sites"]} == catalog_ids
    assert all(item["homepage"] != "https://example.edu/library" for item in summary["sites"])


def test_suggestion_honeypot_does_not_store(client):
    from sqlalchemy import func, select

    from publicpapers.models import UptimeSuggestion

    posted = client.post(
        "/api/uptime/suggestions",
        json={"url": "https://example.edu/", "company": "bot-filled"},
    )
    assert posted.status_code == 200
    assert posted.json()["stored"] is False
    form = client.post(
        "/uptime/suggest",
        data={"url": "https://example.edu/", "company": "bot-filled"},
        follow_redirects=True,
    )
    assert form.status_code == 200
    assert "Thanks. A person will review this suggestion." in form.text
    session = client.app.state.Session()
    try:
        count = session.scalar(select(func.count()).select_from(UptimeSuggestion))
        assert count == 0
    finally:
        session.close()


def test_suggestion_rejects_private_url(client):
    bad = client.post("/api/uptime/suggestions", json={"url": "https://127.0.0.1/secret"})
    assert bad.status_code == 400
    assert bad.json()["error"] == "bad_url"
    form = client.post("/uptime/suggest", data={"url": "http://localhost/admin"})
    assert form.status_code == 200
    assert "public" in form.text.lower()


def test_suggestion_rate_limit(client):
    for index in range(5):
        response = client.post(
            "/api/uptime/suggestions",
            json={"url": f"https://example.edu/{index}"},
        )
        assert response.status_code == 200, response.text
    blocked = client.post("/api/uptime/suggestions", json={"url": "https://example.edu/too-many"})
    assert blocked.status_code == 429
    assert blocked.json()["error"] == "rate_limited"
    assert blocked.headers.get("retry-after")


def test_admin_and_cli_list_pending_suggestions(client, monkeypatch, tmp_path):
    from publicpapers.jobs.uptime import main as uptime_main
    from tests.test_api import admin_auth, auth, make_user

    created = client.post(
        "/api/uptime/suggestions",
        json={"url": "https://example.edu/pending", "note": "Please add"},
    )
    assert created.status_code == 200
    denied = client.get("/api/admin/uptime/suggestions")
    assert denied.status_code in {401, 403}
    make_user(client, "reader")
    reader = client.get("/api/admin/uptime/suggestions", headers=auth("reader"))
    assert reader.status_code == 403
    listed = client.get("/api/admin/uptime/suggestions", headers=admin_auth())
    assert listed.status_code == 200, listed.text
    rows = listed.json()["suggestions"]
    assert len(rows) == 1
    assert rows[0]["url"] == "https://example.edu/pending"
    assert rows[0]["status"] == "pending"
    assert "ip_hash" in rows[0]
    assert "testclient" not in rows[0]["ip_hash"]

    db_path = tmp_path / "uptime-cli.db"
    monkeypatch.setenv("PUBLICPAPERS_DATABASE_URL", f"sqlite+pysqlite:///{db_path}")
    monkeypatch.setenv("PUBLICPAPERS_DEV_AUTH", "1")
    monkeypatch.setenv("PUBLICPAPERS_PUBLIC_BASE_URL", "http://localhost:8000")
    from publicpapers.config import get_settings
    from publicpapers.db import init_db, make_engine, make_session_factory
    from publicpapers.uptime.suggest import create_suggestion

    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine, corpus_indexes=False)
    factory = make_session_factory(engine)
    with factory() as session:
        create_suggestion(
            session,
            url="https://example.edu/cli",
            ip="203.0.113.9",
            secret=settings.secret_key,
        )
    engine.dispose()

    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        assert uptime_main(["suggestions"]) == 0
    payload = __import__("json").loads(buf.getvalue())
    assert payload["count"] == 1
    assert payload["suggestions"][0]["url"] == "https://example.edu/cli"
    assert payload["suggestions"][0]["status"] == "pending"
    assert "203.0.113.9" not in buf.getvalue()


def test_redirect_limit_and_login_are_blocked_not_down():
    from publicpapers.uptime.classify import looks_like_login_url

    limited = classify_probe(status_code=None, response_ms=30, error_type="redirect_limit")
    looped = classify_probe(status_code=None, response_ms=30, error_type="redirect_loop")
    login = classify_probe(status_code=None, response_ms=30, error_type="login_redirect")
    assert limited.state == "blocked"
    assert looped.state == "blocked"
    assert login.state == "blocked"
    assert combine_site_state(limited, login) == "reachable"
    assert looks_like_login_url("https://id.elsevier.com/as/authorization.oauth2?client_id=SCOPUS")
    assert looks_like_login_url("https://idp.springer.com/authorize?response_type=cookie")
    assert not looks_like_login_url("https://www.nature.com/articles/s41586-020-2649-2")


def test_404_article_does_not_degrade_check_round(client):
    from publicpapers.uptime.check import run_check_round
    from publicpapers.uptime.sites import Site

    sites = (
        Site("hal", "HAL", "CCSD", "Preprints and indexes", "https://hal.science/", "https://hal.science/browse"),
    )

    def probe(url: str) -> ProbeResult:
        if url.endswith("/browse"):
            return classify_probe(status_code=404, response_ms=40, error_type=None, body=b"missing")
        return classify_probe(status_code=200, response_ms=90, error_type=None, body=b"ok")

    session = client.app.state.Session()
    try:
        run_check_round(session, probe=probe, sites=sites, workers=1)
    finally:
        session.close()
    reset_uptime_cache()
    data = client.get("/api/uptime").json()
    hal = next(item for item in data["sites"] if item["id"] == "hal")
    assert hal["state"] == "up"
    assert data["counts"]["degraded"] == 0


def test_robots_200_is_reachable_not_up(client):
    from publicpapers.uptime.check import run_check_round
    from publicpapers.uptime.sites import Site

    sites = (
        Site("wiley", "Wiley Online Library", "Wiley", "Wiley", "https://onlinelibrary.wiley.com/", "https://onlinelibrary.wiley.com/doi/1"),
    )

    def probe(url: str) -> ProbeResult:
        if url.endswith("/robots.txt") or url.endswith("/favicon.ico"):
            return classify_probe(status_code=200, response_ms=40, error_type=None, body=b"User-agent: *")
        return classify_probe(status_code=403, response_ms=30, error_type=None, body=b"forbidden")

    session = client.app.state.Session()
    try:
        run_check_round(session, probe=probe, sites=sites, workers=1)
    finally:
        session.close()
    reset_uptime_cache()
    wiley = next(item for item in client.get("/api/uptime").json()["sites"] if item["id"] == "wiley")
    assert wiley["state"] == "reachable"


def test_api_json_can_mark_site_up(client):
    from publicpapers.uptime.check import run_check_round
    from publicpapers.uptime.sites import Site

    sites = (
        Site(
            "figshare",
            "figshare",
            "Digital Science",
            "Data repositories",
            "https://figshare.com/",
            "https://figshare.com/articles/1",
            "https://api.figshare.com/v2/articles?page_size=1",
        ),
    )

    def probe(url: str) -> ProbeResult:
        if "api.figshare.com" in url:
            return classify_probe(status_code=200, response_ms=50, error_type=None, body=b'[{"id":1}]')
        if url.endswith("/robots.txt") or url.endswith("/favicon.ico"):
            return classify_probe(status_code=200, response_ms=20, error_type=None, body=b"ok")
        return classify_probe(status_code=403, response_ms=30, error_type=None, body=b"forbidden")

    session = client.app.state.Session()
    try:
        run_check_round(session, probe=probe, sites=sites, workers=1)
    finally:
        session.close()
    reset_uptime_cache()
    figshare = next(item for item in client.get("/api/uptime").json()["sites"] if item["id"] == "figshare")
    assert figshare["state"] == "up"

