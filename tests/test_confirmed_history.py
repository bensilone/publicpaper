"""Signed-in contributors see confirmed studies only after consensus."""

from datetime import timedelta

from sqlalchemy import select

from publicpapers.models import Contributor
from publicpapers.service import issue_token, utcnow
from tests.test_api import auth, make_user
from tests.test_findings import _contributor, _item, _paper, _touch

HELPER = "helper-hist"
OTHER = "other-hist"
EMPTY = "empty-hist"
SECRET_TITLE = "SECRET-TITLE-hist unpublished queue"
SECRET_DOI = "10.9/secret-hist"
HALF_TITLE = "SECRET-HALF-hist still in progress"
HALF_DOI = "10.9/half-hist"
PRIVATE_TITLE = "SECRET-PRIVATE-hist closed paper"
PRIVATE_DOI = "10.9/private-hist"
HIDDEN_TITLE = "SECRET-HIDDEN-hist calibration paper"
HIDDEN_DOI = "10.9/hidden-hist"
OTHER_TITLE = "OTHER-TITLE-hist confirmed by someone else"
OTHER_DOI = "10.9/other-hist"
PUBLIC_TITLE = "PUBLIC-TITLE-hist confirmed paper"
PUBLIC_DOI = "10.9/done-hist"
OLDER_TITLE = "PUBLIC-TITLE-hist older confirmed paper"
OLDER_DOI = "10.9/older-hist"
CAL_TITLE = "SECRET-CAL-hist calibration source"
CAL_DOI = "10.9/cal-hist"


def _secrets() -> tuple[str, ...]:
    return (
        SECRET_TITLE,
        SECRET_DOI,
        HALF_TITLE,
        HALF_DOI,
        PRIVATE_TITLE,
        PRIVATE_DOI,
        HIDDEN_TITLE,
        HIDDEN_DOI,
        OTHER_TITLE,
        OTHER_DOI,
        CAL_TITLE,
        CAL_DOI,
    )


def _seed_history(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        helper = _contributor(session, HELPER)
        other = _contributor(session, OTHER)
        empty = _contributor(session, EMPTY)

        older = _paper(
            session,
            doi=OLDER_DOI,
            title=OLDER_TITLE,
            confirmed=True,
            year=2016,
        )
        older.confirmed_at = now - timedelta(days=4)
        older_a = _item(
            session,
            older,
            text="Older sentence A.",
            label="consistent",
            quote="Older sentence A.",
            evidence={"check": "grim", "consistent": True, "mean": "1.00", "n": 4},
            when=now - timedelta(days=4),
        )
        older_b = _item(
            session,
            older,
            text="Older sentence B.",
            label="consistent",
            quote="Older sentence B.",
            evidence={"check": "grim", "consistent": True, "mean": "2.00", "n": 4},
            when=now - timedelta(days=4),
        )
        older_b.position = 1
        _touch(session, helper, older_a, agreed=True, when=now - timedelta(days=5))
        _touch(session, helper, older_b, agreed=False, when=now - timedelta(days=5))

        done = _paper(
            session,
            doi=PUBLIC_DOI,
            title=PUBLIC_TITLE,
            confirmed=True,
            year=2021,
        )
        done.confirmed_at = now - timedelta(hours=3)
        done_item = _item(
            session,
            done,
            text="Public sentence.",
            label="consistent",
            quote="Public sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "4.50", "n": 10},
            when=now - timedelta(hours=3),
        )
        hidden_on_done = _item(
            session,
            done,
            text="Hidden plant on a confirmed paper.",
            label="consistent",
            quote="Hidden plant on a confirmed paper.",
            evidence={"check": "grim", "consistent": True, "mean": "9.00", "n": 10},
            when=now - timedelta(hours=3),
            hidden=True,
        )
        _touch(session, helper, done_item, agreed=True, when=now - timedelta(hours=6))
        _touch(session, helper, hidden_on_done, agreed=True, when=now - timedelta(hours=6))

        open_paper = _paper(session, doi=SECRET_DOI, title=SECRET_TITLE, confirmed=False)
        open_item = _item(session, open_paper, text="Open sentence.", label=None, quote=None, evidence=None, when=None)
        _touch(session, helper, open_item, agreed=False, when=now)
        _touch(session, empty, open_item, agreed=False, when=now)

        half = _paper(session, doi=HALF_DOI, title=HALF_TITLE, confirmed=False)
        half_done = _item(
            session,
            half,
            text="Half cleared sentence.",
            label="consistent",
            quote="Half cleared sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "3.00", "n": 6},
            when=now - timedelta(minutes=20),
        )
        _item(session, half, text="Half still open.", label=None, quote=None, evidence=None, when=None)
        _touch(session, helper, half_done, agreed=True, when=now - timedelta(hours=1))

        private = _paper(
            session,
            doi=PRIVATE_DOI,
            title=PRIVATE_TITLE,
            confirmed=True,
            public=False,
        )
        private_item = _item(
            session,
            private,
            text="Private sentence.",
            label="consistent",
            quote="Private sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "5.00", "n": 8},
            when=now - timedelta(hours=2),
        )
        _touch(session, helper, private_item, agreed=True, when=now - timedelta(hours=2))

        hidden_only = _paper(session, doi=HIDDEN_DOI, title=HIDDEN_TITLE, confirmed=True)
        hidden_item = _item(
            session,
            hidden_only,
            text="Hidden only sentence.",
            label="consistent",
            quote="Hidden only sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "6.00", "n": 8},
            when=now - timedelta(hours=2),
            hidden=True,
        )
        visible_unchecked = _item(
            session,
            hidden_only,
            text="Visible unchecked sentence.",
            label="consistent",
            quote="Visible unchecked sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "6.10", "n": 8},
            when=now - timedelta(hours=2),
        )
        visible_unchecked.position = 1
        _touch(session, helper, hidden_item, agreed=True, when=now - timedelta(hours=2))

        other_paper = _paper(session, doi=OTHER_DOI, title=OTHER_TITLE, confirmed=True, year=2019)
        other_item = _item(
            session,
            other_paper,
            text="Other contributor sentence.",
            label="consistent",
            quote="Other contributor sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "7.00", "n": 8},
            when=now - timedelta(hours=1),
        )
        _touch(session, other, other_item, agreed=True, when=now - timedelta(hours=1))

        calibration = _paper(
            session,
            doi=CAL_DOI,
            title=CAL_TITLE,
            confirmed=True,
            source="calibration",
        )
        cal_item = _item(
            session,
            calibration,
            text="Calibration sentence.",
            label="consistent",
            quote="Calibration sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "8.00", "n": 8},
            when=now - timedelta(hours=1),
        )
        _touch(session, helper, cal_item, agreed=True, when=now - timedelta(hours=1))
        session.commit()
        helper_id = helper.id
        empty_id = empty.id
    finally:
        session.close()
    make_user(client, HELPER)
    make_user(client, OTHER)
    make_user(client, EMPTY)
    return helper_id, empty_id


def test_signed_in_contributor_sees_confirmed_public_studies(client):
    _seed_history(client)
    payload = client.get("/api/me/confirmed", headers=auth(HELPER)).json()
    assert payload["total"] == 2
    assert [row["doi"] for row in payload["papers"]] == [PUBLIC_DOI, OLDER_DOI]
    newest = payload["papers"][0]
    older = payload["papers"][1]
    assert newest["title"] == PUBLIC_TITLE
    assert newest["doi_url"] == f"https://doi.org/{PUBLIC_DOI}"
    assert newest["paper_path"] == f"/lookup?doi={PUBLIC_DOI}"
    assert newest["year"] == 2021
    assert newest["field"] == "biology"
    assert newest["field_label"] == "Biology"
    assert newest["status"] == "confirmed"
    assert newest["items_checked"] == 1
    assert newest["confirmed_at"]
    assert older["title"] == OLDER_TITLE
    assert older["items_checked"] == 2
    assert older["year"] == 2016
    assert payload["recorded_submissions"] >= 2

    page = client.get("/me/confirmed", headers=auth(HELPER))
    assert page.status_code == 200
    assert PUBLIC_TITLE in page.text
    assert OLDER_TITLE in page.text
    assert PUBLIC_DOI in page.text
    assert f"https://doi.org/{PUBLIC_DOI}" in page.text
    assert f"/lookup?doi={PUBLIC_DOI}" in page.text
    assert "1 item you checked" in page.text
    assert "2 items you checked" in page.text
    assert "Confirmed" in page.text
    assert "Biology" in page.text
    assert ">Confirmed studies</h1>" in page.text
    folded = page.text.casefold()
    assert "fraud" not in folded
    assert "prize" not in folded
    assert "PublicPapers" not in page.text
    account = client.get("/me", headers=auth(HELPER))
    assert account.status_code == 200
    assert 'href="/me/confirmed"' in account.text


def test_unconfirmed_hidden_private_and_other_contributors_stay_blind(client):
    _seed_history(client)
    api = client.get("/api/me/confirmed", headers=auth(HELPER))
    page = client.get("/me/confirmed", headers=auth(HELPER))
    other = client.get("/api/me/confirmed", headers=auth(OTHER))
    assert api.status_code == 200
    assert page.status_code == 200
    bodies = (api.text, page.text)
    for body in bodies:
        for secret in _secrets():
            assert secret not in body
        assert "Hidden plant on a confirmed paper." not in body
        assert "Hidden only sentence." not in body
    assert OTHER_TITLE in other.text
    assert OTHER_DOI in other.text
    assert PUBLIC_TITLE not in other.text
    assert PUBLIC_DOI not in other.text
    other_page = client.get("/me/confirmed", headers=auth(OTHER))
    assert OTHER_TITLE in other_page.text
    assert PUBLIC_TITLE not in other_page.text
    for secret in (SECRET_TITLE, SECRET_DOI, HALF_TITLE, HALF_DOI):
        assert secret not in other_page.text


def test_empty_state_when_submissions_exist_but_nothing_is_confirmed(client):
    _seed_history(client)
    payload = client.get("/api/me/confirmed", headers=auth(EMPTY)).json()
    assert payload["total"] == 0
    assert payload["papers"] == []
    assert payload["recorded_submissions"] == 1
    page = client.get("/me/confirmed", headers=auth(EMPTY))
    assert page.status_code == 200
    assert "No confirmed studies yet." in page.text
    assert "independent verification reaches consensus" in page.text
    assert "You have 1 recorded submission." in page.text
    for secret in _secrets():
        assert secret not in page.text
    assert SECRET_TITLE not in client.get("/api/me/confirmed", headers=auth(EMPTY)).text


def test_unauthenticated_api_is_401_and_page_requires_sign_in(client):
    missing = client.get("/api/me/confirmed")
    assert missing.status_code == 401
    assert missing.json()["error"] == "token_missing"
    invalid = client.get("/api/me/confirmed", headers={"Authorization": "Bearer not-a-real-token"})
    assert invalid.status_code == 401
    page = client.get("/me/confirmed", follow_redirects=False)
    assert page.status_code == 302
    assert page.headers["location"].endswith("/auth/github")
    bad_page = client.get(
        "/me/confirmed",
        headers={"Authorization": "Bearer not-a-real-token"},
        follow_redirects=False,
    )
    assert bad_page.status_code == 302
    home = client.get("/")
    assert 'href="/me/confirmed"' not in home.text
    make_user(client, HELPER)
    signed = client.get("/", headers=auth(HELPER))
    assert 'href="/me/confirmed"' not in signed.text
    assert 'href="/me"' in signed.text
    account = client.get("/me", headers=auth(HELPER))
    assert 'href="/me/confirmed"' in account.text


def test_cookie_session_can_read_confirmed_history(client):
    _seed_history(client)
    session = client.app.state.Session()
    try:
        helper = session.scalar(select(Contributor).where(Contributor.github_login == HELPER))
        raw = issue_token(session, helper)
        session.commit()
    finally:
        session.close()
    client.cookies.set("pp_token", raw)
    page = client.get("/me/confirmed")
    assert page.status_code == 200
    assert PUBLIC_TITLE in page.text
    api = client.get("/api/me/confirmed")
    assert api.status_code == 200
    assert api.json()["papers"][0]["doi"] == PUBLIC_DOI
    client.cookies.clear()


def test_confirmed_history_paginates_newest_first(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        helper = _contributor(session, "pager-hist")
        for index in range(3):
            paper = _paper(
                session,
                doi=f"10.9/page-hist-{index}",
                title=f"Paged confirmed {index}",
                confirmed=True,
            )
            paper.confirmed_at = now - timedelta(hours=index)
            item = _item(
                session,
                paper,
                text=f"Paged sentence {index}.",
                label="consistent",
                quote=f"Paged sentence {index}.",
                evidence={"check": "grim", "consistent": True, "mean": "1.00", "n": 4},
                when=now - timedelta(hours=index),
            )
            _touch(session, helper, item, agreed=True, when=now - timedelta(hours=index + 1))
        session.commit()
    finally:
        session.close()
    make_user(client, "pager-hist")
    first = client.get("/api/me/confirmed", headers=auth("pager-hist"), params={"limit": 2, "page": 1}).json()
    second = client.get("/api/me/confirmed", headers=auth("pager-hist"), params={"limit": 2, "page": 2}).json()
    assert first["total"] == 3
    assert [row["doi"] for row in first["papers"]] == ["10.9/page-hist-0", "10.9/page-hist-1"]
    assert [row["doi"] for row in second["papers"]] == ["10.9/page-hist-2"]
    bad = client.get("/api/me/confirmed", headers=auth("pager-hist"), params={"limit": 0})
    assert bad.status_code == 422
    html = client.get("/me/confirmed", headers=auth("pager-hist"))
    assert html.status_code == 200
    assert "Paged confirmed 0" in html.text
