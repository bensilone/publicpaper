"""Contributor reports. A report is a note. It does not edit a paper."""

from datetime import timedelta

from sqlalchemy import select, text

from publicpapers.models import Paper, SiteReport
from publicpapers.service import new_id, utcnow
from tests.test_api import auth


def test_create_report_returns_id_and_stores_a_trimmed_message(client):
    response = client.post(
        "/api/reports",
        headers=auth("reporter"),
        json={
            "kind": " Bug ",
            "message": "  The findings page fails.  ",
            "paper_id": "  ",
            "item_id": None,
            "url": " https://publicpaper.org/findings ",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == {"id", "status"}
    assert body["status"] == "open"
    session = client.app.state.Session()
    try:
        row = session.get(SiteReport, body["id"])
        assert row.message == "The findings page fails."
        assert row.kind == "bug"
        assert row.paper_id is None
        assert row.item_id is None
        assert row.url == "https://publicpaper.org/findings"
        assert row.status == "open"
        assert row.resolved_at is None
    finally:
        session.close()


def test_report_validation(client):
    missing = client.post("/api/reports", json={"kind": "bug", "message": "The page is broken."})
    assert missing.status_code == 401
    assert missing.json()["error"] == "token_missing"

    short = client.post(
        "/api/reports",
        headers=auth("reporter"),
        json={"kind": "bug", "message": "too short"},
    )
    assert short.status_code == 422
    assert short.json()["error"] == "message_too_short"

    padded = client.post(
        "/api/reports",
        headers=auth("reporter"),
        json={"kind": "other", "message": "  too short  "},
    )
    assert padded.status_code == 422
    assert padded.json()["error"] == "message_too_short"

    long = client.post(
        "/api/reports",
        headers=auth("reporter"),
        json={"kind": "bug", "message": "x" * 2001},
    )
    assert long.status_code == 422
    assert long.json()["error"] == "message_too_long"

    kind = client.post(
        "/api/reports",
        headers=auth("reporter"),
        json={"kind": "complaint", "message": "The page is broken."},
    )
    assert kind.status_code == 422
    assert kind.json()["error"] == "bad_kind"

    extra = client.post(
        "/api/reports",
        headers=auth("reporter"),
        json={"kind": "bug", "message": "The page is broken.", "note": "no"},
    )
    assert extra.status_code == 422
    assert extra.json()["error"] == "bad_request"

    exact = client.post(
        "/api/reports",
        headers=auth("reporter"),
        json={"kind": "bad_task", "message": "x" * 2000},
    )
    assert exact.status_code == 201


def test_report_rate_limit_is_per_account_per_utc_day(client):
    for _ in range(20):
        response = client.post(
            "/api/reports",
            headers=auth("busy"),
            json={"kind": "other", "message": "The task cannot be done."},
        )
        assert response.status_code == 201, response.text
    blocked = client.post(
        "/api/reports",
        headers=auth("busy"),
        json={"kind": "other", "message": "The task cannot be done."},
    )
    assert blocked.status_code == 429
    assert blocked.json()["error"] == "report_limit"
    other = client.post(
        "/api/reports",
        headers=auth("calm"),
        json={"kind": "other", "message": "The task cannot be done."},
    )
    assert other.status_code == 201


def test_admin_list_filters_and_status_update_leave_the_paper_alone(client):
    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/report-paper",
            title="A public paper",
            authors=["Ada"],
            year=2020,
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash="sha256:test",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(paper)
        session.commit()
        paper_id = paper.id
    finally:
        session.close()

    first = client.post(
        "/api/reports",
        headers=auth("reporter"),
        json={
            "kind": "wrong_field",
            "message": "This paper is filed under the wrong field.",
            "paper_id": paper_id,
        },
    )
    assert first.status_code == 201, first.text
    second = client.post(
        "/api/reports",
        headers=auth("reporter"),
        json={"kind": "broken_page", "message": "The lookup page does not load."},
    )
    assert second.status_code == 201, second.text

    session = client.app.state.Session()
    try:
        older = session.get(SiteReport, first.json()["id"])
        older.created_at = utcnow() - timedelta(days=2)
        session.commit()
        cutoff = (utcnow() - timedelta(hours=1)).isoformat()
    finally:
        session.close()

    stranger = client.get("/api/admin/reports", headers=auth("reporter"))
    assert stranger.status_code == 403
    assert stranger.json()["error"] == "admin_required"
    stranger_post = client.post(
        f"/api/admin/reports/{first.json()['id']}",
        headers=auth("reporter"),
        json={"status": "resolved"},
    )
    assert stranger_post.status_code == 403
    anonymous = client.get("/api/admin/reports")
    assert anonymous.status_code == 401

    bad_status = client.get("/api/admin/reports", headers=auth("bensilone"), params={"status": "closed"})
    assert bad_status.status_code == 422
    assert bad_status.json()["error"] == "bad_status"
    bad_since = client.get("/api/admin/reports", headers=auth("bensilone"), params={"since": "yesterday"})
    assert bad_since.status_code == 422
    assert bad_since.json()["error"] == "bad_since"

    listed = client.get(
        "/api/admin/reports",
        headers=auth("bensilone"),
        params={"status": "open", "since": cutoff},
    )
    assert listed.status_code == 200, listed.text
    reports = listed.json()["reports"]
    assert [row["id"] for row in reports] == [second.json()["id"]]
    assert reports[0]["reporter_login"] == "reporter"
    assert reports[0]["kind"] == "broken_page"
    assert reports[0]["status"] == "open"

    newest = client.get("/api/admin/reports", headers=auth("bensilone"))
    assert [row["id"] for row in newest.json()["reports"]] == [second.json()["id"], first.json()["id"]]

    updated = client.post(
        f"/api/admin/reports/{first.json()['id']}",
        headers=auth("bensilone"),
        json={"status": "resolved"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["status"] == "resolved"
    assert updated.json()["resolved_at"]

    dismissed = client.post(
        f"/api/admin/reports/{second.json()['id']}",
        headers=auth("bensilone"),
        json={"status": "dismissed"},
    )
    assert dismissed.status_code == 200
    assert dismissed.json()["status"] == "dismissed"

    open_rows = client.get("/api/admin/reports", headers=auth("bensilone"), params={"status": "open"})
    assert open_rows.json()["reports"] == []
    resolved = client.get("/api/admin/reports", headers=auth("bensilone"), params={"status": "resolved"})
    assert [row["id"] for row in resolved.json()["reports"]] == [first.json()["id"]]

    missing = client.post(
        "/api/admin/reports/missing-report",
        headers=auth("bensilone"),
        json={"status": "resolved"},
    )
    assert missing.status_code == 404
    reopen = client.post(
        f"/api/admin/reports/{first.json()['id']}",
        headers=auth("bensilone"),
        json={"status": "open"},
    )
    assert reopen.status_code == 422
    assert reopen.json()["error"] == "bad_status"

    session = client.app.state.Session()
    try:
        stored = session.get(Paper, paper_id)
        assert stored.field == "biology"
        assert session.scalar(select(SiteReport).where(SiteReport.paper_id == paper_id)).status == "resolved"
    finally:
        session.close()


def test_site_report_upgrade_is_idempotent(client):
    from publicpapers.db import upgrade_schema

    engine = client.app.state.engine
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE site_report"))
    upgrade_schema(engine, corpus_indexes=False)
    upgrade_schema(engine, corpus_indexes=False)
    created = client.post(
        "/api/reports",
        headers=auth("reporter"),
        json={"kind": "bug", "message": "The page is broken."},
    )
    assert created.status_code == 201, created.text


def test_site_points_agents_at_the_report_endpoint(client):
    home = client.get("/")
    assert home.status_code == 200
    assert "POST /api/reports" in home.text
    page = client.get("/how-it-works")
    assert "POST /api/reports" in page.text
    assert "A person reviews the report." in page.text
    join = client.get("/join.txt").text
    assert "POST http://localhost:8000/api/reports" in join
    assert "report_limit" in join
    assert "does not change a paper" in join
