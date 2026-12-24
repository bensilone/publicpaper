"""Signed-in contributors see only their own submissions, in plain English."""

from datetime import timedelta

from sqlalchemy import select

from publicpapers.models import Contributor, CorpusPaper, Paper, Submission
from publicpapers.service import issue_token, new_id, utcnow
from tests.test_api import auth, make_user
from tests.test_findings import _contributor, _item, _paper, _touch

OWNER = "owner-subs"
OTHER = "other-subs"
EMPTY = "empty-subs"
OWNER_TITLE = "OWNER-TITLE-subs pending paper"
OWNER_DOI = "10.9/owner-subs"
OWNER_PMCID = "PMC9001001"
CONFIRMED_TITLE = "OWNER-TITLE-subs confirmed paper"
CONFIRMED_DOI = "10.9/owner-subs-done"
FLAG_TITLE = "OWNER-TITLE-subs flagged paper"
FLAG_DOI = "10.9/owner-subs-flag"
OTHER_TITLE = "SECRET-OTHER-subs someone else's paper"
OTHER_DOI = "10.9/other-subs"
HIDDEN_TEXT = "SECRET-HIDDEN-subs calibration sentence that must stay unnamed."
HIDDEN_TITLE = "Calibration items"
CAL_TITLE = "SECRET-CAL-subs calibration source"
OTHER_VERDICT = "statistically_impossible"
OTHER_VERDICT_TEXT = "Statistically impossible"
OWNER_QUOTE = "The treated group had a mean score of 5.20 (N = 10) on the integer scale."
TABLE_QUOTE = "Table 2. Mean scores for the treated and control groups."
REF_QUOTE = "Smith J. Example study. Journal of Examples. 2018."
CODE_QUOTE = "The analysis script is available at the linked repository."
JOURNAL = "Journal of Private Submissions"


def _assert_private_headers(response) -> None:
    cache = response.headers.get("cache-control", "").lower()
    robots = response.headers.get("x-robots-tag", "").lower()
    assert "private" in cache
    assert "no-store" in cache
    assert "noindex" in robots
    assert "nofollow" in robots


def _seed(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        owner = _contributor(session, OWNER)
        other = _contributor(session, OTHER)
        empty = _contributor(session, EMPTY)

        pending = _paper(session, doi=OWNER_DOI, title=OWNER_TITLE, confirmed=False, year=2017)
        pending.pmcid = OWNER_PMCID
        pending_item = _item(
            session,
            pending,
            text=OWNER_QUOTE,
            label=None,
            quote=None,
            evidence=None,
            when=None,
            kind="statistic",
        )
        pending_item.supporter_count = 3
        _touch(session, owner, pending_item, agreed=False, when=now - timedelta(hours=1))
        _touch(session, other, pending_item, agreed=False, when=now - timedelta(minutes=40))
        session.flush()
        rival = session.scalar(
            select(Submission).where(
                Submission.contributor_id == other.id,
                Submission.item_id == pending_item.id,
            )
        )
        rival.server_label = OTHER_VERDICT
        rival.bot_label = OTHER_VERDICT

        table_paper = _paper(
            session,
            doi="10.9/owner-subs-table",
            title="OWNER-TITLE-subs table paper",
            confirmed=False,
            year=2015,
        )
        table_item = _item(
            session,
            table_paper,
            text=TABLE_QUOTE,
            label=None,
            quote=None,
            evidence=None,
            when=None,
            kind="table",
        )
        _touch(session, owner, table_item, agreed=False, when=now - timedelta(hours=2))

        ref_paper = _paper(
            session,
            doi="10.9/owner-subs-ref",
            title="OWNER-TITLE-subs reference paper",
            confirmed=False,
            year=2014,
        )
        ref_item = _item(
            session,
            ref_paper,
            text=REF_QUOTE,
            label=None,
            quote=None,
            evidence=None,
            when=None,
            kind="reference",
        )
        _touch(session, owner, ref_item, agreed=False, when=now - timedelta(hours=3))

        code_paper = _paper(
            session,
            doi="10.9/owner-subs-code",
            title="OWNER-TITLE-subs code paper",
            confirmed=False,
            year=2013,
        )
        code_item = _item(
            session,
            code_paper,
            text=CODE_QUOTE,
            label=None,
            quote=None,
            evidence=None,
            when=None,
            kind="code_consistency",
        )
        _touch(session, owner, code_item, agreed=False, when=now - timedelta(hours=4))

        done = _paper(session, doi=CONFIRMED_DOI, title=CONFIRMED_TITLE, confirmed=True, year=2021)
        done.confirmed_at = now - timedelta(hours=5)
        done_item = _item(
            session,
            done,
            text="Confirmed consistent sentence.",
            label="consistent",
            quote="Confirmed consistent sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "4.50", "n": 10},
            when=now - timedelta(hours=5),
        )
        _touch(session, owner, done_item, agreed=True, when=now - timedelta(hours=6))

        flagged = _paper(session, doi=FLAG_DOI, title=FLAG_TITLE, confirmed=True, year=2020)
        flagged.confirmed_at = now - timedelta(hours=7)
        flag_item = _item(
            session,
            flagged,
            text="Confirmed inconsistent sentence.",
            label="inconsistent",
            quote="Confirmed inconsistent sentence.",
            evidence={"check": "grim", "consistent": False, "mean": "4.51", "n": 10},
            when=now - timedelta(hours=7),
        )
        _touch(session, owner, flag_item, agreed=True, when=now - timedelta(hours=8))
        session.flush()
        flag_row = session.scalar(
            select(Submission).where(
                Submission.contributor_id == owner.id,
                Submission.item_id == flag_item.id,
            )
        )
        flag_row.server_label = "inconsistent"
        flag_row.bot_label = "inconsistent"

        other_paper = _paper(session, doi=OTHER_DOI, title=OTHER_TITLE, confirmed=False)
        other_only = _item(
            session,
            other_paper,
            text="SECRET-OTHER-QUOTE-subs not yours.",
            label=None,
            quote=None,
            evidence=None,
            when=None,
        )
        _touch(session, other, other_only, agreed=False, when=now)

        hidden_paper = session.scalar(select(Paper).where(Paper.source == "calibration"))
        if hidden_paper is None:
            hidden_paper = _paper(
                session,
                doi="10.9/hidden-subs",
                title=HIDDEN_TITLE,
                confirmed=False,
                public=False,
                source="calibration",
            )
        hidden_item = _item(
            session,
            hidden_paper,
            text=HIDDEN_TEXT,
            label=None,
            quote=None,
            evidence=None,
            when=None,
            hidden=True,
        )
        _touch(session, owner, hidden_item, agreed=False, when=now - timedelta(minutes=10))

        cal = _paper(
            session,
            doi="10.9/cal-subs",
            title=CAL_TITLE,
            confirmed=True,
            source="calibration",
            public=False,
        )
        cal_item = _item(
            session,
            cal,
            text="SECRET-CAL-QUOTE-subs",
            label="consistent",
            quote="SECRET-CAL-QUOTE-subs",
            evidence={"check": "grim", "consistent": True, "mean": "8.00", "n": 8},
            when=now,
        )
        _touch(session, owner, cal_item, agreed=True, when=now)

        session.add(
            CorpusPaper(
                id=new_id(),
                pmcid=OWNER_PMCID,
                doi=OWNER_DOI,
                title=OWNER_TITLE,
                journal=JOURNAL,
                year=2017,
                field="biology",
                source="europepmc",
                source_url="",
                created_at=now,
                updated_at=now,
                paper_id=pending.id,
            )
        )
        session.commit()
        owner_id = owner.id
        other_id = other.id
    finally:
        session.close()
    make_user(client, OWNER)
    make_user(client, OTHER)
    make_user(client, EMPTY)
    return owner_id, other_id


def test_unauthenticated_access_is_blocked(client):
    missing = client.get("/api/me/submissions")
    assert missing.status_code == 401
    _assert_private_headers(missing)
    invalid = client.get("/api/me/submissions", headers={"Authorization": "Bearer not-a-real-token"})
    assert invalid.status_code == 401
    _assert_private_headers(invalid)
    page = client.get("/my-submissions", follow_redirects=False)
    assert page.status_code == 302
    assert page.headers["location"].endswith("/auth/github")
    _assert_private_headers(page)
    bad_page = client.get(
        "/my-submissions",
        headers={"Authorization": "Bearer not-a-real-token"},
        follow_redirects=False,
    )
    assert bad_page.status_code == 302
    _assert_private_headers(bad_page)
    home = client.get("/")
    assert 'href="/my-submissions"' not in home.text


def test_account_sees_only_its_own_submissions(client):
    owner_id, other_id = _seed(client)
    owner_api = client.get("/api/me/submissions", headers=auth(OWNER))
    other_api = client.get("/api/me/submissions", headers=auth(OTHER))
    owner_page = client.get("/my-submissions", headers=auth(OWNER))
    other_page = client.get("/my-submissions", headers=auth(OTHER))
    assert owner_api.status_code == 200
    assert owner_page.status_code == 200
    _assert_private_headers(owner_api)
    _assert_private_headers(owner_page)
    owner_blob = owner_api.text + owner_page.text
    other_blob = other_api.text + other_page.text
    assert OWNER_TITLE in owner_blob
    assert CONFIRMED_TITLE in owner_blob
    assert FLAG_TITLE in owner_blob
    assert OTHER_TITLE not in owner_blob
    assert OTHER_DOI not in owner_blob
    assert "SECRET-OTHER-QUOTE-subs" not in owner_blob
    assert OTHER_TITLE in other_blob
    assert CONFIRMED_TITLE not in other_blob
    assert FLAG_TITLE not in other_blob
    assert "OWNER-TITLE-subs table paper" not in other_blob
    probed = client.get(
        "/api/me/submissions",
        headers=auth(OWNER),
        params={"account_id": other_id, "contributor_id": other_id, "login": OTHER},
    )
    assert probed.status_code == 200
    assert OTHER_TITLE not in probed.text
    assert OWNER_TITLE in probed.text
    html_probe = client.get(
        "/my-submissions",
        headers=auth(OWNER),
        params={"account_id": other_id, "contributor_id": other_id},
    )
    assert OTHER_TITLE not in html_probe.text
    assert owner_id != other_id


def test_plain_english_status_hides_votes_and_hidden_tests(client):
    _seed(client)
    api = client.get("/api/me/submissions", headers=auth(OWNER))
    page = client.get("/my-submissions", headers=auth(OWNER))
    assert api.status_code == 200
    payload = api.json()
    assert payload["summary_total"] == 6
    assert payload["pending_count"] == 4
    assert payload["confirmed_count"] == 2
    kinds = {row["check_kind_label"] for row in payload["submissions"]}
    assert "Statistic check" in kinds
    assert "Table check" in kinds
    assert "Reference check" in kinds
    assert "Code check" in kinds
    pending = next(row for row in payload["submissions"] if row["doi"] == OWNER_DOI)
    assert pending["verdict_label"] == "Consistent"
    assert pending["verdict_detail"] == "The printed values match the check."
    assert pending["consensus_status"] == "pending"
    assert pending["consensus_label"] == "Pending — waiting on independent checks"
    assert pending["journal"] == JOURNAL
    assert pending["year"] == 2017
    assert pending["pmc_url"].endswith(f"/{OWNER_PMCID}/")
    assert pending["paper_path"] is None
    assert "supporter_count" not in pending
    assert "touches" not in pending
    assert "is_hidden_test" not in pending
    confirmed = next(row for row in payload["submissions"] if row["doi"] == CONFIRMED_DOI)
    assert confirmed["consensus_label"] == "Confirmed consistent"
    assert confirmed["paper_path"] == f"/lookup?doi={CONFIRMED_DOI}"
    flagged = next(row for row in payload["submissions"] if row["doi"] == FLAG_DOI)
    assert flagged["verdict_label"] == "Inconsistent with printed values"
    assert flagged["consensus_label"] == "Confirmed inconsistent"
    blob = api.text + page.text
    folded = blob.casefold()
    assert "pending — waiting on independent checks" in folded
    assert "confirmed consistent" in folded
    assert "confirmed inconsistent" in folded
    assert "what your agent found" in page.text.casefold()
    assert "this page is private to your signed-in account" in page.text.casefold()
    assert "statistic check" in folded
    assert "table check" in folded
    assert "reference check" in folded
    assert "code check" in folded
    assert OWNER_QUOTE in blob
    assert JOURNAL in blob
    assert HIDDEN_TEXT not in blob
    assert HIDDEN_TITLE not in blob
    assert CAL_TITLE not in blob
    assert "SECRET-CAL-QUOTE-subs" not in blob
    assert "is_hidden_test" not in folded
    assert "hidden test" not in folded
    assert "calibration" not in folded
    assert OTHER_VERDICT not in blob
    assert OTHER_VERDICT_TEXT not in blob
    assert "supporter" not in folded
    assert "independent accounts" not in folded
    assert "vote" not in folded
    assert "fraud" not in folded
    assert "prize" not in folded
    assert "consistent" not in {row.get("verdict_label") for row in payload["submissions"]}
    account = client.get("/me", headers=auth(OWNER))
    assert 'href="/my-submissions"' in account.text


def test_status_filter_and_pagination(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        owner = _contributor(session, "pager-subs")
        for index in range(3):
            paper = _paper(
                session,
                doi=f"10.9/page-subs-{index}",
                title=f"Paged submission {index}",
                confirmed=index == 0,
            )
            item = _item(
                session,
                paper,
                text=f"Paged sentence {index}.",
                label="consistent" if index == 0 else None,
                quote=f"Paged sentence {index}.",
                evidence={"check": "grim", "consistent": True, "mean": "1.00", "n": 4} if index == 0 else None,
                when=now - timedelta(hours=index) if index == 0 else None,
            )
            _touch(session, owner, item, agreed=index == 0, when=now - timedelta(hours=index))
        session.commit()
    finally:
        session.close()
    make_user(client, "pager-subs")
    first = client.get(
        "/api/me/submissions",
        headers=auth("pager-subs"),
        params={"limit": 2, "page": 1},
    ).json()
    second = client.get(
        "/api/me/submissions",
        headers=auth("pager-subs"),
        params={"limit": 2, "page": 2},
    ).json()
    assert first["total"] == 3
    assert [row["doi"] for row in first["submissions"]] == ["10.9/page-subs-0", "10.9/page-subs-1"]
    assert [row["doi"] for row in second["submissions"]] == ["10.9/page-subs-2"]
    pending = client.get(
        "/api/me/submissions",
        headers=auth("pager-subs"),
        params={"status": "pending"},
    ).json()
    confirmed = client.get(
        "/api/me/submissions",
        headers=auth("pager-subs"),
        params={"status": "confirmed"},
    ).json()
    assert pending["total"] == 2
    assert confirmed["total"] == 1
    assert confirmed["submissions"][0]["doi"] == "10.9/page-subs-0"
    bad = client.get("/api/me/submissions", headers=auth("pager-subs"), params={"limit": 0})
    assert bad.status_code == 422
    html = client.get("/my-submissions", headers=auth("pager-subs"), params={"limit": 2})
    assert html.status_code == 200
    assert "Paged submission 0" in html.text
    filtered = client.get("/my-submissions", headers=auth("pager-subs"), params={"status": "confirmed"})
    assert "Paged submission 0" in filtered.text
    assert "Paged submission 1" not in filtered.text
    paged = client.get("/my-submissions", headers=auth("pager-subs"), params={"page": 1})
    assert "Page 1 of" in paged.text


def test_robots_and_sitemap_keep_the_page_private(client):
    robots = client.get("/robots.txt")
    sitemap = client.get("/sitemap.xml")
    assert robots.status_code == 200
    assert "Disallow: /my-submissions" in robots.text
    assert "/my-submissions" not in sitemap.text
    assert "/api/me/submissions" not in sitemap.text


def test_cookie_session_can_read_own_submissions(client):
    _seed(client)
    session = client.app.state.Session()
    try:
        owner = session.scalar(select(Contributor).where(Contributor.github_login == OWNER))
        raw = issue_token(session, owner)
        session.commit()
    finally:
        session.close()
    client.cookies.set("pp_token", raw)
    page = client.get("/my-submissions")
    assert page.status_code == 200
    assert OWNER_TITLE in page.text
    api = client.get("/api/me/submissions")
    assert api.status_code == 200
    assert any(row["doi"] == OWNER_DOI for row in api.json()["submissions"])
    client.cookies.clear()


def test_empty_state_stays_private(client):
    _seed(client)
    page = client.get("/my-submissions", headers=auth(EMPTY))
    assert page.status_code == 200
    assert "No submissions yet." in page.text
    assert "private to your signed-in account" in page.text
    payload = client.get("/api/me/submissions", headers=auth(EMPTY)).json()
    assert payload["summary_total"] == 0
    assert payload["submissions"] == []
