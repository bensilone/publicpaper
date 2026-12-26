"""Signed-in contributors see only their own submissions, in plain English."""

from datetime import timedelta
from html import unescape
from urllib.parse import parse_qs, unquote, urlparse

from sqlalchemy import select

from publicpapers.models import Contributor, CorpusPaper, Paper, Submission
from publicpapers.service import issue_token, new_id, own_submission_share_text, utcnow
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
    assert pending["consensus_label"] == "Waiting on peers — needs independent checks"
    assert pending["journal"] == JOURNAL
    assert pending["year"] == 2017
    assert pending["pmc_url"].endswith(f"/{OWNER_PMCID}/")
    assert pending["paper_path"] is None
    assert "supporter_count" not in pending
    assert "touches" not in pending
    assert "is_hidden_test" not in pending
    confirmed = next(row for row in payload["submissions"] if row["doi"] == CONFIRMED_DOI)
    assert confirmed["consensus_label"] == "Item confirmed — consistent"
    assert confirmed["paper_path"] == f"/lookup?doi={CONFIRMED_DOI}"
    flagged = next(row for row in payload["submissions"] if row["doi"] == FLAG_DOI)
    assert flagged["verdict_label"] == "Inconsistent with printed values"
    assert flagged["consensus_label"] == "Item confirmed — inconsistent"
    blob = api.text + page.text
    folded = blob.casefold()
    assert "waiting on peers — needs independent checks" in folded
    assert "item confirmed — consistent" in folded
    assert "item confirmed — inconsistent" in folded
    assert "what your agent found" in page.text.casefold()
    assert "this page is private to your signed-in account" in page.text.casefold()
    assert "items your agent checked" in page.text.casefold()
    assert "each row is a single item" in page.text.casefold()
    assert "a study appears on public pages only after every item on it is confirmed" in page.text.casefold()
    assert "Waiting on peers" in page.text
    assert "Items confirmed" in page.text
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
    assert "Items your agent checks will appear here." in page.text
    assert "private to your signed-in account" in page.text
    payload = client.get("/api/me/submissions", headers=auth(EMPTY)).json()
    assert payload["summary_total"] == 0
    assert payload["submissions"] == []


FILTER_LOGIN = "filter-subs"
PENDING_ONLY = "pending-only-subs"
PAGE_FILTER = "page-filter-subs"


def _set_own_label(session, contributor_id: str, item_id: str, label: str) -> None:
    row = session.scalar(
        select(Submission).where(
            Submission.contributor_id == contributor_id,
            Submission.item_id == item_id,
        )
    )
    row.server_label = label
    row.bot_label = label


def _add_own_row(
    session,
    owner,
    *,
    doi: str,
    title: str,
    kind: str,
    own_label: str,
    confirmed_label: str | None,
    when,
    confirmed: bool,
):
    paper = _paper(session, doi=doi, title=title, confirmed=confirmed, year=2019)
    if confirmed:
        paper.confirmed_at = when
    item = _item(
        session,
        paper,
        text=f"{title} sentence.",
        label=confirmed_label,
        quote=f"{title} sentence." if confirmed_label else None,
        evidence={"check": "grim", "consistent": confirmed_label == "consistent"} if confirmed_label else None,
        when=when if confirmed_label else None,
        kind=kind,
    )
    _touch(session, owner, item, agreed=bool(confirmed_label), when=when)
    session.flush()
    _set_own_label(session, owner.id, item.id, own_label)
    return item


def _seed_filters(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        owner = _contributor(session, FILTER_LOGIN)
        rows = (
            ("10.9/filter-pending-stat", "FILTER-TITLE pending statistic", "statistic", "consistent", None, False),
            ("10.9/filter-pending-table", "FILTER-TITLE pending table", "table", "statistically_impossible", None, False),
            ("10.9/filter-pending-ref", "FILTER-TITLE pending reference", "reference", "not_applicable", None, False),
            ("10.9/filter-pending-code", "FILTER-TITLE pending code", "code_consistency", "rng_match_disclosed", None, False),
            ("10.9/filter-pending-meta", "FILTER-TITLE pending metadata", "metadata_check", "no_match", None, False),
            ("10.9/filter-confirmed-stat", "FILTER-TITLE confirmed statistic", "statistic", "consistent", "consistent", True),
            ("10.9/filter-confirmed-table", "FILTER-TITLE confirmed table", "table", "inconsistent", "inconsistent", True),
            ("10.9/filter-confirmed-ref", "FILTER-TITLE confirmed reference", "reference", "not_applicable", "not_applicable", True),
            ("10.9/filter-confirmed-code", "FILTER-TITLE confirmed code", "code_consistency", "consistent", "rng_match_disclosed", True),
        )
        for index, (doi, title, kind, own_label, confirmed_label, confirmed) in enumerate(rows):
            _add_own_row(
                session,
                owner,
                doi=doi,
                title=title,
                kind=kind,
                own_label=own_label,
                confirmed_label=confirmed_label,
                when=now - timedelta(hours=index + 1),
                confirmed=confirmed,
            )
        session.commit()
    finally:
        session.close()
    make_user(client, FILTER_LOGIN)


def _payload(client, **params):
    response = client.get("/api/me/submissions", headers=auth(FILTER_LOGIN), params=params)
    assert response.status_code == 200, response.text
    _assert_private_headers(response)
    return response.json()


def _dois(payload) -> set[str]:
    return {row["doi"] for row in payload["submissions"]}


def test_expanded_status_kind_and_verdict_filters(client):
    _seed_filters(client)
    all_rows = _payload(client)
    assert all_rows["summary_total"] == 9
    assert all_rows["pending_count"] == 5
    assert all_rows["confirmed_count"] == 4
    assert all_rows["status"] == ""
    assert all_rows["kind"] == ""
    assert all_rows["verdict"] == ""
    assert all_rows["total"] == 9

    pending = _payload(client, status="pending")
    confirmed = _payload(client, status="confirmed")
    assert pending["total"] == 5
    assert confirmed["total"] == 4
    assert pending["summary_total"] == 9
    assert confirmed["pending_count"] == 5
    assert all(row["consensus_status"] == "pending" for row in pending["submissions"])
    assert all(row["consensus_status"].startswith("confirmed_") for row in confirmed["submissions"])

    consistent = _payload(client, status="confirmed_consistent")
    inconsistent = _payload(client, status="confirmed_inconsistent")
    not_applicable = _payload(client, status="confirmed_not_applicable")
    assert _dois(consistent) == {"10.9/filter-confirmed-stat", "10.9/filter-confirmed-code"}
    assert _dois(inconsistent) == {"10.9/filter-confirmed-table"}
    assert _dois(not_applicable) == {"10.9/filter-confirmed-ref"}
    assert {row["consensus_status"] for row in consistent["submissions"]} == {"confirmed_consistent"}
    assert {row["consensus_status"] for row in inconsistent["submissions"]} == {"confirmed_inconsistent"}
    assert {row["consensus_status"] for row in not_applicable["submissions"]} == {"confirmed_not_applicable"}

    for kind, doi in (
        ("statistic", {"10.9/filter-pending-stat", "10.9/filter-confirmed-stat"}),
        ("table", {"10.9/filter-pending-table", "10.9/filter-confirmed-table"}),
        ("reference", {"10.9/filter-pending-ref", "10.9/filter-confirmed-ref"}),
        ("code_consistency", {"10.9/filter-pending-code", "10.9/filter-confirmed-code"}),
        ("metadata_check", {"10.9/filter-pending-meta"}),
    ):
        filtered = _payload(client, kind=kind)
        assert _dois(filtered) == doi
        assert filtered["kind"] == kind
        assert filtered["summary_total"] == 9

    own_consistent = _payload(client, verdict="consistent")
    own_inconsistent = _payload(client, verdict="inconsistent")
    own_na = _payload(client, verdict="not_applicable")
    assert _dois(own_consistent) == {
        "10.9/filter-pending-stat",
        "10.9/filter-pending-code",
        "10.9/filter-pending-meta",
        "10.9/filter-confirmed-stat",
        "10.9/filter-confirmed-code",
    }
    assert _dois(own_inconsistent) == {
        "10.9/filter-pending-table",
        "10.9/filter-confirmed-table",
    }
    assert _dois(own_na) == {
        "10.9/filter-pending-ref",
        "10.9/filter-confirmed-ref",
    }

    combined = _payload(
        client,
        status="pending",
        kind="statistic",
        verdict="consistent",
    )
    assert _dois(combined) == {"10.9/filter-pending-stat"}
    assert combined["total"] == 1
    assert combined["summary_total"] == 9
    assert combined["confirmed_count"] == 4

    combined_confirmed = _payload(
        client,
        status="confirmed_inconsistent",
        kind="table",
        verdict="inconsistent",
    )
    assert _dois(combined_confirmed) == {"10.9/filter-confirmed-table"}

    page = client.get(
        "/my-submissions",
        headers=auth(FILTER_LOGIN),
        params={"status": "confirmed_not_applicable", "kind": "reference", "verdict": "not_applicable"},
    )
    assert page.status_code == 200
    _assert_private_headers(page)
    assert "FILTER-TITLE confirmed reference" in page.text
    assert "FILTER-TITLE pending statistic" not in page.text
    assert "Item confirmed — not applicable" in page.text
    assert "Check kind" in page.text
    assert "Agent verdict" in page.text
    assert "Item confirmed (all)" in page.text
    assert 'value="pending"' in page.text
    assert 'value="confirmed"' in page.text
    assert 'value="confirmed_consistent"' in page.text
    assert 'value="confirmed_inconsistent"' in page.text
    assert 'value="confirmed_not_applicable"' in page.text
    assert "1 matching" in page.text
    assert 'href="/my-submissions"' in page.text
    assert ">Clear</a>" in page.text
    assert "9" in page.text
    folded = page.text.casefold()
    assert "fraud" not in folded
    assert "prize" not in folded


def test_invalid_submission_filters_return_422(client):
    _seed_filters(client)
    cases = (
        {"status": "closed"},
        {"kind": "grim"},
        {"verdict": "flagged"},
        {"status": "confirmed_consistent", "kind": "unknown"},
        {"status": "pending", "verdict": "maybe"},
    )
    for params in cases:
        api = client.get("/api/me/submissions", headers=auth(FILTER_LOGIN), params=params)
        page = client.get("/my-submissions", headers=auth(FILTER_LOGIN), params=params)
        assert api.status_code == 422, params
        assert page.status_code == 422, params
        _assert_private_headers(api)
        _assert_private_headers(page)
        assert api.json()["error"] in {"bad_status", "bad_kind", "bad_verdict"}


def test_pagination_preserves_active_filters(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        owner = _contributor(session, PAGE_FILTER)
        for index in range(21):
            _add_own_row(
                session,
                owner,
                doi=f"10.9/page-filter-{index}",
                title=f"PAGE-FILTER title {index}",
                kind="statistic" if index < 21 else "table",
                own_label="consistent",
                confirmed_label=None,
                when=now - timedelta(minutes=index),
                confirmed=False,
            )
        session.commit()
    finally:
        session.close()
    make_user(client, PAGE_FILTER)
    first = client.get(
        "/api/me/submissions",
        headers=auth(PAGE_FILTER),
        params={"status": "pending", "kind": "statistic", "verdict": "consistent", "limit": 20, "page": 1},
    ).json()
    second = client.get(
        "/api/me/submissions",
        headers=auth(PAGE_FILTER),
        params={"status": "pending", "kind": "statistic", "verdict": "consistent", "limit": 20, "page": 2},
    ).json()
    assert first["total"] == 21
    assert len(first["submissions"]) == 20
    assert len(second["submissions"]) == 1
    html = client.get(
        "/my-submissions",
        headers=auth(PAGE_FILTER),
        params={"status": "pending", "kind": "statistic", "verdict": "consistent"},
    )
    assert html.status_code == 200
    assert "Page 1 of 2" in html.text
    assert 'href="/my-submissions?page=2&amp;status=pending&amp;kind=statistic&amp;verdict=consistent"' in html.text
    next_page = client.get(
        "/my-submissions",
        headers=auth(PAGE_FILTER),
        params={"page": 2, "status": "pending", "kind": "statistic", "verdict": "consistent"},
    )
    assert "Page 2 of 2" in next_page.text
    assert 'href="/my-submissions?page=1&amp;status=pending&amp;kind=statistic&amp;verdict=consistent"' in next_page.text
    assert ">Clear</a>" in next_page.text
    assert "21 matching" in next_page.text


def _share_bits(page_text: str) -> tuple[str, str]:
    marker = 'data-share-text="'
    start = page_text.index(marker) + len(marker)
    end = page_text.index('"', start)
    copy_text = unescape(page_text[start:end])
    href_marker = 'href="https://x.com/intent/tweet?text='
    href_start = page_text.index(href_marker) + len('href="')
    href_end = page_text.index('"', href_start)
    share_url = unescape(page_text[href_start:href_end])
    query = parse_qs(urlparse(share_url).query)
    tweet = unquote(query["text"][0])
    return copy_text, tweet


def test_share_stats_use_aggregate_counts_only(client):
    _seed(client)
    page = client.get("/my-submissions", headers=auth(OWNER))
    assert page.status_code == 200
    _assert_private_headers(page)
    assert "Share stats on X" in page.text
    assert 'target="_blank"' in page.text
    assert 'rel="noopener noreferrer"' in page.text
    assert "Copy stats" in page.text
    assert 'id="copy-stats"' in page.text
    copy_text, tweet = _share_bits(page.text)
    expected = own_submission_share_text(6, 2)
    assert copy_text == expected
    assert tweet == expected
    assert expected == (
        "I've checked 6 items (2 items confirmed) on scientific papers "
        "at Public Paper: https://publicpaper.org"
    )
    for secret in (
        OWNER_TITLE,
        OWNER_DOI,
        CONFIRMED_TITLE,
        CONFIRMED_DOI,
        FLAG_TITLE,
        FLAG_DOI,
        OTHER_TITLE,
        OTHER_DOI,
        "OWNER-TITLE-subs table paper",
        "10.9/owner-subs-table",
        "inconsistent",
        "pending",
    ):
        assert secret not in copy_text
        assert secret not in tweet
    folded = page.text.casefold()
    assert "fraud" not in folded
    assert "prize" not in folded
    assert "prizes" not in folded

    now = utcnow()
    session = client.app.state.Session()
    try:
        owner = _contributor(session, PENDING_ONLY)
        _add_own_row(
            session,
            owner,
            doi="10.9/pending-only-share",
            title="PENDING-ONLY secret title",
            kind="statistic",
            own_label="consistent",
            confirmed_label=None,
            when=now,
            confirmed=False,
        )
        session.commit()
    finally:
        session.close()
    make_user(client, PENDING_ONLY)
    pending_page = client.get("/my-submissions", headers=auth(PENDING_ONLY))
    pending_copy, pending_tweet = _share_bits(pending_page.text)
    pending_expected = own_submission_share_text(1, 0)
    assert pending_copy == pending_expected
    assert pending_tweet == pending_expected
    assert pending_expected == (
        "I've checked 1 item on scientific papers at Public Paper: "
        "https://publicpaper.org"
    )
    assert "PENDING-ONLY secret title" not in pending_copy
    assert "10.9/pending-only-share" not in pending_copy
    assert "(0 confirmed)" not in pending_copy
    assert "(0 items confirmed)" not in pending_copy
    assert "(0 with consensus)" not in pending_copy

    empty_page = client.get("/my-submissions", headers=auth(EMPTY))
    empty_copy, empty_tweet = _share_bits(empty_page.text)
    empty_expected = own_submission_share_text(0, 0)
    assert empty_copy == empty_expected
    assert empty_tweet == empty_expected
    assert "https://publicpaper.org" in empty_copy
    assert "fraud" not in empty_copy.casefold()
    assert "prize" not in empty_copy.casefold()


def test_share_text_helper_stays_neutral():
    assert "fraud" not in own_submission_share_text(12, 3).casefold()
    assert "prize" not in own_submission_share_text(12, 3).casefold()
    assert own_submission_share_text(1200, 34) == (
        "I've checked 1,200 items (34 items confirmed) on scientific papers "
        "at Public Paper: https://publicpaper.org"
    )
    assert own_submission_share_text(1, 1) == (
        "I've checked 1 item (1 item confirmed) on scientific papers "
        "at Public Paper: https://publicpaper.org"
    )
    assert "item" in own_submission_share_text(1200, 34).casefold()
    assert "confirmed" in own_submission_share_text(1200, 34).casefold()
