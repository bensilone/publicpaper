"""Confirmed findings stay free of open work. The leaderboard ranks recorded submissions."""

import re
from datetime import timedelta

from publicpapers.models import Contributor, Item, Lease, Paper, Submission
from publicpapers.service import new_id, recent_findings, utcnow
from tests.test_api import add_paper, make_user

SECRET_TITLE = "SECRET-TITLE-b9 unpublished queue"
SECRET_QUOTE = "SECRET-QUOTE-b9 the treated mean was 9.99."
HALF_QUOTE = "SECRET-HALF-b9 this item cleared before the paper did."
PUBLIC_TITLE = "PUBLIC-TITLE-b9 confirmed paper"
PUBLIC_QUOTE = "PUBLIC-QUOTE-b9 the printed mean is 4.50."
FLAG_QUOTE = "PUBLIC-FLAG-b9 the printed mean is 4.51."
OLD_LOGIN = "old-hand-b9"
NEW_LOGIN = "new-hand-b9"
QUIET_LOGIN = "quiet-hand-b9"


def _contributor(session, login: str) -> Contributor:
    row = Contributor(
        id=new_id(),
        github_id=login,
        github_login=login,
        github_created_at=utcnow() - timedelta(days=800),
        created_at=utcnow() - timedelta(days=40),
        fields=[],
        kinds=[],
        recency="any",
        test_correct=3,
        test_total=3,
    )
    session.add(row)
    session.flush()
    return row


def _paper(
    session,
    *,
    doi: str,
    title: str,
    confirmed: bool,
    year: int = 2018,
    public: bool = True,
    source: str = "pmc_oa",
) -> Paper:
    paper = Paper(
        id=new_id(),
        doi=doi,
        title=title,
        authors=["Ada Smith"],
        year=year,
        field="biology",
        source=source,
        public=public,
        content_hash="sha256:findings",
        storage_key="",
        byte_size=1,
        confirmed_at=utcnow() - timedelta(hours=2) if confirmed else None,
        created_at=utcnow() - timedelta(days=3),
    )
    session.add(paper)
    session.flush()
    return paper


def _item(
    session,
    paper: Paper,
    *,
    text: str,
    label: str | None,
    quote: str | None,
    evidence: dict | None,
    when,
    kind: str = "statistic",
    hidden: bool = False,
) -> Item:
    item = Item(
        id=new_id(),
        paper_id=paper.id,
        kind=kind,
        position=0,
        text=text,
        is_hidden_test=hidden,
        confirmed_label=label,
        confirmed_quote=quote,
        confirmed_evidence=evidence,
        confirmed_at=when,
        supporter_count=5 if label else 0,
        confirmed_contributor_ids=[new_id()] if label else None,
    )
    session.add(item)
    session.flush()
    return item


def _touch(
    session,
    contributor: Contributor,
    item: Item,
    *,
    agreed: bool,
    when,
    voided: bool = False,
) -> None:
    lease = Lease(
        id=new_id(),
        contributor_id=contributor.id,
        item_id=item.id,
        created_at=when,
        expires_at=when + timedelta(minutes=30),
        submitted_at=when,
    )
    session.add(lease)
    session.flush()
    session.add(
        Submission(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item.id,
            lease_id=lease.id,
            model="secret-model-b9",
            quote=item.confirmed_quote or item.text,
            extraction={"check": "grim", "mean": "9.99", "n": 10},
            bot_label="consistent",
            server_label=item.confirmed_label or "consistent",
            server_evidence=item.confirmed_evidence or {},
            fingerprint="fp-b9",
            in_confirmed_result=agreed,
            created_at=when,
            voided_at=when if voided else None,
        )
    )


def test_unconfirmed_work_stays_off_findings_pages(client):
    make_user(client, QUIET_LOGIN)
    add_paper(
        client,
        doi="10.9/open-b9",
        field="biology",
        texts=[("statistic", SECRET_QUOTE)],
    )
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        open_paper = session.scalar(select(Paper).where(Paper.doi == "10.9/open-b9"))
        open_paper.title = SECRET_TITLE
        open_item = session.scalar(select(Item).where(Item.paper_id == open_paper.id))
        quiet = session.scalar(select(Contributor).where(Contributor.github_login == QUIET_LOGIN))
        _touch(session, quiet, open_item, agreed=False, when=utcnow())

        half = _paper(session, doi="10.9/half-b9", title="Half public paper", confirmed=False)
        _item(
            session,
            half,
            text=HALF_QUOTE,
            label="consistent",
            quote=HALF_QUOTE,
            evidence={"check": "grim", "consistent": True, "mean": "4.00", "n": 8},
            when=utcnow() - timedelta(minutes=30),
        )

        done = _paper(session, doi="10.9/done-b9", title=PUBLIC_TITLE, confirmed=True, year=2020)
        newer = utcnow() - timedelta(minutes=5)
        older = utcnow() - timedelta(hours=5)
        _item(
            session,
            done,
            text=PUBLIC_QUOTE,
            label="consistent",
            quote=PUBLIC_QUOTE,
            evidence={"check": "grim", "consistent": True, "mean": "4.50", "n": 10},
            when=older,
        )
        flagged = _item(
            session,
            done,
            text=FLAG_QUOTE,
            label="statistically_impossible",
            quote=FLAG_QUOTE,
            evidence={"check": "pvalue", "p_recomputed": 0.04, "statistic": 2.1, "df": 18, "test": "t", "p_reported": "0.20"},
            when=newer,
        )
        flagged.position = 1
        session.commit()
    finally:
        session.close()

    secrets = (SECRET_TITLE, SECRET_QUOTE, HALF_QUOTE)
    page = client.get("/")
    findings = client.get("/findings/items")
    recent = client.get("/api/findings/recent")
    assert page.status_code == 200
    assert findings.status_code == 200
    assert recent.status_code == 200
    # A timestamp such as 09.998287 contains the digits 9.99. Match the mean as its own value.
    assert re.search(r"\b9\.99\b", "2026-12-14T23:43:09.998287+00:00") is None
    for body in (page.text, findings.text, recent.text):
        for secret in secrets:
            assert secret not in body
        assert re.search(r"\b9\.99\b", body) is None
    # Recorded public submissions appear on the homepage model chart as a family.
    # The stored model string stays off the public pages.
    assert "secret-model-b9" not in page.text
    assert "Other" in page.text
    assert QUIET_LOGIN in page.text
    assert "secret-model-b9" not in findings.text
    assert "secret-model-b9" not in recent.text
    stats = client.get("/api/stats")
    assert stats.status_code == 200
    assert "secret-model-b9" not in stats.text
    assert any(row["label"] == "Other" for row in stats.json()["checks_by_model"])
    assert QUIET_LOGIN not in findings.text
    assert QUIET_LOGIN not in recent.text
    assert PUBLIC_TITLE in page.text
    assert PUBLIC_QUOTE not in page.text
    assert FLAG_QUOTE not in page.text
    assert "1 substantive flag" in page.text
    assert "2020" in page.text
    assert 'href="/lookup?doi=10.9/done-b9"' in page.text
    assert 'href="/findings"' in page.text
    assert "<details" not in page.text.split('aria-label="Recent findings"', 1)[1].split('aria-label="Leaderboard"', 1)[0]

    payload = recent.json()
    assert payload["total"] == 2
    assert [row["quote"] for row in payload["findings"]] == [FLAG_QUOTE, PUBLIC_QUOTE]
    assert payload["findings"][0]["label"] == "statistically_impossible"
    assert payload["findings"][0]["check"] == "pvalue"
    assert "confirmed_contributor_ids" not in recent.text
    assert "extraction" not in payload["findings"][0]

    grim = client.get("/findings/items", params={"kind": "grim"})
    assert grim.status_code == 200
    assert PUBLIC_QUOTE not in grim.text
    assert FLAG_QUOTE not in grim.text
    flagged_only = client.get("/findings/items")
    assert PUBLIC_TITLE in flagged_only.text
    assert PUBLIC_QUOTE not in flagged_only.text
    assert FLAG_QUOTE not in flagged_only.text
    assert "Reported p = 0.20" in flagged_only.text or "Reported p = 0.2" in flagged_only.text
    assert "No confirmed findings match these filters." in client.get("/findings/items", params={"kind": "reference"}).text


def test_leaderboard_counts_only_agreeing_touches_and_windows(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        old = _contributor(session, OLD_LOGIN)
        fresh = _contributor(session, NEW_LOGIN)
        quiet = _contributor(session, QUIET_LOGIN)
        first = _paper(session, doi="10.9/board-a", title="Board A", confirmed=True)
        second = _paper(session, doi="10.9/board-b", title="Board B", confirmed=True)
        open_paper = _paper(session, doi="10.9/board-open", title=SECRET_TITLE, confirmed=False)
        item_a = _item(
            session,
            first,
            text="Board A sentence.",
            label="consistent",
            quote="Board A sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "1.00", "n": 4},
            when=now - timedelta(days=1),
        )
        item_b = _item(
            session,
            second,
            text="Board B sentence.",
            label="consistent",
            quote="Board B sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "2.00", "n": 4},
            when=now - timedelta(hours=1),
        )
        item_open = _item(session, open_paper, text=SECRET_QUOTE, label=None, quote=None, evidence=None, when=None)
        _touch(session, old, item_a, agreed=True, when=now - timedelta(days=10))
        _touch(session, old, item_b, agreed=True, when=now - timedelta(days=10))
        _touch(session, fresh, item_b, agreed=True, when=now - timedelta(days=1))
        _touch(session, quiet, item_open, agreed=False, when=now)
        session.commit()
    finally:
        session.close()

    all_time = client.get("/api/leaderboard").json()
    assert all_time["window"] == "all"
    assert [row["login"] for row in all_time["contributors"]] == [OLD_LOGIN, NEW_LOGIN, QUIET_LOGIN]
    assert all_time["contributors"][0]["submissions"] == 2
    assert all_time["contributors"][0]["confirmed_checks"] == 2
    assert all_time["contributors"][0]["papers_helped"] == 2
    assert all_time["contributors"][0]["score"] == 72
    assert all_time["contributors"][1]["submissions"] == 1
    assert all_time["contributors"][1]["confirmed_checks"] == 1
    assert all_time["contributors"][1]["papers_helped"] == 1
    assert all_time["contributors"][1]["score"] == 36
    assert all_time["contributors"][2]["submissions"] == 1
    assert all_time["contributors"][2]["confirmed_checks"] == 0
    assert all_time["contributors"][2]["papers_helped"] == 0
    assert all_time["contributors"][2]["score"] == 1
    assert SECRET_TITLE not in client.get("/api/leaderboard").text

    week = client.get("/api/leaderboard", params={"window": "7d"}).json()["contributors"]
    assert [row["login"] for row in week] == [NEW_LOGIN, QUIET_LOGIN]
    assert week[0]["submissions"] == 1
    assert week[0]["confirmed_checks"] == 1
    assert week[0]["score"] == 36
    assert week[1]["submissions"] == 1
    assert week[1]["confirmed_checks"] == 0
    assert week[1]["score"] == 1
    month = client.get("/api/leaderboard", params={"window": "30d"}).json()["contributors"]
    assert {row["login"] for row in month} == {OLD_LOGIN, NEW_LOGIN, QUIET_LOGIN}
    month_old = next(row for row in month if row["login"] == OLD_LOGIN)
    assert month_old["submissions"] == 2
    assert month_old["confirmed_checks"] == 2
    assert month_old["papers_helped"] == 2
    assert month_old["score"] == 72

    page = client.get("/leaderboard", params={"window": "7d"})
    assert page.status_code == 200
    assert "7 days" in page.text
    assert NEW_LOGIN in page.text
    assert OLD_LOGIN not in page.text
    assert QUIET_LOGIN in page.text
    assert f"https://github.com/{NEW_LOGIN}" in page.text
    assert (
        "Score = 1 pt per recorded submission, +10 per confirmed check, +25 per confirmed paper, "
        "+15 per Layer 2 review, +30 more per Layer 2 review once that study reaches consensus, "
        "+20 per accepted open question, +40 per reproduced, extended, or challenged public finding, "
        "and +75 per proposed lead that becomes public. Private leads and failed reproductions earn "
        "no Discovery points. Confirmation weight uses one reliability factor: 0.75 with no scored hidden tests, "
        "otherwise the average of the hidden-test factor and the agreement factor. "
        "Test accuracy is the share of hidden calibration items passed (shown after 3 scored)."
        in page.text
    )
    assert 'class="leaderboard-note"' in page.text
    table_at = page.text.find('<table class="leaderboard-table">')
    note_at = page.text.find('class="leaderboard-note"')
    assert table_at != -1
    assert note_at > table_at
    css = client.get("/static/style.css").text
    assert ".lede, .page-intro p, .hero p { max-width: 65ch; }" in css
    note_rule = css.split(".leaderboard-note {", 1)[1].split("}", 1)[0]
    assert "max-width: none" in note_rule
    assert "font-size: 0.92em" in note_rule
    home = client.get("/")
    assert OLD_LOGIN in home.text
    assert QUIET_LOGIN in home.text
    assert "1 pt per recorded submission, +10 per confirmed item, +25 per confirmed study" in home.text
    assert "+15 per Layer 2 review" in home.text
    assert SECRET_TITLE not in home.text


def _open_items(session, paper: Paper, count: int, prefix: str) -> list[Item]:
    items = []
    for index in range(count):
        items.append(
            _item(
                session,
                paper,
                text=f"{prefix} {index}.",
                label=None,
                quote=None,
                evidence=None,
                when=None,
            )
        )
        items[-1].position = index
    return items


def test_unconfirmed_public_submissions_appear_with_submission_score(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        early = _contributor(session, "early-hand-b9")
        paper = _paper(session, doi="10.9/early-open", title="Open board paper", confirmed=False)
        for item in _open_items(session, paper, 3, "Open check"):
            _touch(session, early, item, agreed=False, when=now)
        session.commit()
    finally:
        session.close()

    board = client.get("/api/leaderboard").json()["contributors"]
    assert [row["login"] for row in board] == ["early-hand-b9"]
    assert board[0]["submissions"] == 3
    assert board[0]["confirmed_checks"] == 0
    assert board[0]["papers_helped"] == 0
    assert board[0]["score"] == 3

    page = client.get("/leaderboard")
    assert page.status_code == 200
    assert "early-hand-b9" in page.text
    assert ">3</td>" in page.text
    home = client.get("/")
    assert "early-hand-b9" in home.text
    assert "3 pts" in home.text
    assert "3 submissions" in home.text


def test_confirmed_results_outrank_many_unconfirmed_submissions(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        busy = _contributor(session, "busy-hand-b9")
        confirmed = _contributor(session, "steady-hand-b9")
        open_paper = _paper(session, doi="10.9/busy-open", title="Busy open paper", confirmed=False)
        done = _paper(session, doi="10.9/steady-done", title="Steady confirmed paper", confirmed=True)
        for item in _open_items(session, open_paper, 20, "Busy check"):
            _touch(session, busy, item, agreed=False, when=now)
        done_item = _item(
            session,
            done,
            text="Steady sentence.",
            label="consistent",
            quote="Steady sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "1.00", "n": 4},
            when=now,
        )
        _touch(session, confirmed, done_item, agreed=True, when=now)
        session.commit()
    finally:
        session.close()

    board = client.get("/api/leaderboard").json()["contributors"]
    assert [row["login"] for row in board] == ["steady-hand-b9", "busy-hand-b9"]
    assert board[0]["score"] == 36
    assert board[0]["confirmed_checks"] == 1
    assert board[0]["papers_helped"] == 1
    assert board[1]["submissions"] == 20
    assert board[1]["score"] == 20
    page = client.get("/leaderboard")
    assert page.text.index("steady-hand-b9") < page.text.index("busy-hand-b9")
    home = client.get("/")
    assert home.text.index("steady-hand-b9") < home.text.index("busy-hand-b9")


def test_leaderboard_excludes_voided_hidden_calibration_and_private_work(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        kept = _contributor(session, "kept-hand-b9")
        voided = _contributor(session, "voided-hand-b9")
        hidden = _contributor(session, "hidden-hand-b9")
        calibrated = _contributor(session, "calib-hand-b9")
        private = _contributor(session, "private-hand-b9")
        public_paper = _paper(session, doi="10.9/kept-open", title="Kept open paper", confirmed=False)
        kept_item = _item(session, public_paper, text="Kept sentence.", label=None, quote=None, evidence=None, when=None)
        void_item = _item(session, public_paper, text="Voided sentence.", label=None, quote=None, evidence=None, when=None)
        void_item.position = 1
        hidden_item = _item(
            session,
            public_paper,
            text="Hidden sentence.",
            label=None,
            quote=None,
            evidence=None,
            when=None,
            hidden=True,
        )
        hidden_item.position = 2
        calibration = _paper(
            session,
            doi="10.9/calib-board",
            title="Calibration board paper",
            confirmed=False,
            source="calibration",
        )
        calib_item = _item(session, calibration, text="Calibration sentence.", label=None, quote=None, evidence=None, when=None)
        secret = _paper(
            session,
            doi="10.9/private-board",
            title="Private board paper",
            confirmed=False,
            public=False,
        )
        private_item = _item(session, secret, text="Private sentence.", label=None, quote=None, evidence=None, when=None)
        _touch(session, kept, kept_item, agreed=False, when=now)
        _touch(session, voided, void_item, agreed=False, when=now, voided=True)
        _touch(session, hidden, hidden_item, agreed=False, when=now)
        _touch(session, calibrated, calib_item, agreed=False, when=now)
        _touch(session, private, private_item, agreed=False, when=now)
        session.commit()
    finally:
        session.close()

    board = client.get("/api/leaderboard").json()["contributors"]
    assert [row["login"] for row in board] == ["kept-hand-b9"]
    assert board[0]["score"] == 1
    page = client.get("/leaderboard").text
    home = client.get("/").text
    for login in ("voided-hand-b9", "hidden-hand-b9", "calib-hand-b9", "private-hand-b9"):
        assert login not in page
        assert login not in home
        assert login not in client.get("/api/leaderboard").text
    assert "kept-hand-b9" in page
    assert "kept-hand-b9" in home


def test_leaderboard_windows_filter_submissions_and_confirmed_counts(client):
    now = utcnow()
    session = client.app.state.Session()
    try:
        mixed = _contributor(session, "mixed-hand-b9")
        stale = _contributor(session, "stale-hand-b9")
        old_paper = _paper(session, doi="10.9/window-old", title="Old confirmed paper", confirmed=True)
        new_paper = _paper(session, doi="10.9/window-new", title="New open paper", confirmed=False)
        old_item = _item(
            session,
            old_paper,
            text="Old confirmed sentence.",
            label="consistent",
            quote="Old confirmed sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "1.00", "n": 4},
            when=now - timedelta(days=10),
        )
        new_item = _item(session, new_paper, text="New open sentence.", label=None, quote=None, evidence=None, when=None)
        stale_item = _item(
            session,
            old_paper,
            text="Stale confirmed sentence.",
            label="consistent",
            quote="Stale confirmed sentence.",
            evidence={"check": "grim", "consistent": True, "mean": "2.00", "n": 4},
            when=now - timedelta(days=10),
        )
        stale_item.position = 1
        _touch(session, mixed, old_item, agreed=True, when=now - timedelta(days=10))
        _touch(session, mixed, new_item, agreed=False, when=now)
        _touch(session, stale, stale_item, agreed=True, when=now - timedelta(days=10))
        session.commit()
    finally:
        session.close()

    week = client.get("/api/leaderboard", params={"window": "7d"}).json()["contributors"]
    assert [row["login"] for row in week] == ["mixed-hand-b9"]
    assert week[0]["submissions"] == 1
    assert week[0]["confirmed_checks"] == 0
    assert week[0]["papers_helped"] == 0
    assert week[0]["score"] == 1

    month = {row["login"]: row for row in client.get("/api/leaderboard", params={"window": "30d"}).json()["contributors"]}
    assert set(month) == {"mixed-hand-b9", "stale-hand-b9"}
    assert month["mixed-hand-b9"]["submissions"] == 2
    assert month["mixed-hand-b9"]["confirmed_checks"] == 1
    assert month["mixed-hand-b9"]["papers_helped"] == 1
    assert month["mixed-hand-b9"]["score"] == 37
    assert month["stale-hand-b9"]["submissions"] == 1
    assert month["stale-hand-b9"]["confirmed_checks"] == 1
    assert month["stale-hand-b9"]["score"] == 36

    all_time = {row["login"]: row for row in client.get("/api/leaderboard").json()["contributors"]}
    assert all_time["mixed-hand-b9"]["score"] == 37
    assert all_time["stale-hand-b9"]["score"] == 36
    page = client.get("/leaderboard", params={"window": "7d"})
    assert "mixed-hand-b9" in page.text
    assert "stale-hand-b9" not in page.text


def test_recent_findings_cache_ignores_a_later_insert(client):
    import publicpapers.service as service

    service._findings_cached = None
    service._findings_cached_at = None
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/cache-b9", title="Cache paper", confirmed=True)
        _item(
            session,
            paper,
            text="First cached quote.",
            label="consistent",
            quote="First cached quote.",
            evidence={"check": "grim", "consistent": True, "mean": "3.00", "n": 6},
            when=utcnow() - timedelta(hours=1),
        )
        session.commit()
        first = recent_findings(session, cache_seconds=30)
        assert first["total"] == 1
        _item(
            session,
            paper,
            text="Second cached quote.",
            label="consistent",
            quote="Second cached quote.",
            evidence={"check": "grim", "consistent": True, "mean": "3.10", "n": 6},
            when=utcnow(),
        )
        session.commit()
        cached = recent_findings(session, cache_seconds=30)
        live = recent_findings(session, cache_seconds=0)
    finally:
        session.close()
        service._findings_cached = None
        service._findings_cached_at = None
    assert cached["total"] == 1
    assert live["total"] == 2


def test_findings_recent_rejects_a_bad_query(client):
    status = client.get("/api/findings/recent", params={"status": "bogus"})
    assert status.status_code == 422
    assert status.json()["error"] == "bad_filter"
    page = client.get("/api/findings/recent", params={"page": 0})
    assert page.status_code == 422
    assert page.json()["error"] == "bad_page"
    deep = client.get("/api/findings/recent", params={"page": 41})
    assert deep.status_code == 422
    assert deep.json()["error"] == "bad_page"
    limit = client.get("/api/findings/recent", params={"limit": 51})
    assert limit.status_code == 422
    assert limit.json()["error"] == "bad_page"
    ok = client.get("/api/findings/recent")
    assert ok.status_code == 200
