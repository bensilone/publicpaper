"""Impact ranking, visual findings pages, permalinks, and share images."""

import struct
from datetime import timedelta

from publicpapers.finding_cards import CHECK_EXPLANATIONS, before_after_line, explanation_for
from publicpapers.impact import (
    CITATION_WEIGHT,
    CONCLUSION_WEIGHT,
    CONFIRMATION_WEIGHT,
    DISCREPANCY_WEIGHT,
    RECENCY_WEIGHT,
    changes_conclusion,
    discrepancy_size,
    impact_score,
)
from publicpapers.models import CorpusPaper, Item, Paper
from publicpapers.service import FINDING_KINDS, new_id, utcnow
from tests.test_findings import _item, _paper
from tests.test_findings_views import _confirm_item


def test_impact_weights_are_documented_and_sum_to_one():
    total = (
        DISCREPANCY_WEIGHT
        + CONCLUSION_WEIGHT
        + CITATION_WEIGHT
        + RECENCY_WEIGHT
        + CONFIRMATION_WEIGHT
    )
    assert abs(total - 1.0) < 1e-9
    assert "0.35" in impact_score.__doc__
    assert "0.25" in impact_score.__doc__


def test_impact_score_ranks_a_threshold_crossing_above_a_small_mismatch():
    now = utcnow()
    crossing = impact_score(
        evidence={
            "check": "pvalue",
            "p_reported": "0.03",
            "p_recomputed": 0.41,
            "statistic": 0.83,
            "df": 28,
            "test": "t",
        },
        label="significance_threshold_mismatch",
        cited_by_count=120,
        confirmed_at=now,
        supporters=8,
        now=now,
    )
    small = impact_score(
        evidence={
            "check": "pvalue",
            "p_reported": "0.04",
            "p_recomputed": 0.045,
            "statistic": 2.1,
            "df": 18,
            "test": "t",
        },
        label="p_value_mismatch",
        cited_by_count=2,
        confirmed_at=now - timedelta(days=400),
        supporters=4,
        now=now,
    )
    assert crossing > small
    assert changes_conclusion(
        {"check": "pvalue", "p_reported": "0.03", "p_recomputed": 0.41},
        "p_value_mismatch",
    )
    assert discrepancy_size(
        {"check": "pvalue", "p_reported": "0.03", "p_recomputed": 0.41},
        "p_value_mismatch",
    ) > discrepancy_size(
        {"check": "pvalue", "p_reported": "0.04", "p_recomputed": 0.045},
        "p_value_mismatch",
    )


def test_consistent_labels_are_not_ranked():
    assert (
        impact_score(
            evidence={"check": "grim", "consistent": True, "mean": "4.50", "n": 10},
            label="consistent",
            cited_by_count=90,
            confirmed_at=utcnow(),
            supporters=6,
        )
        == 0.0
    )


def test_every_check_kind_has_a_plain_explanation():
    for value, _label in FINDING_KINDS:
        assert value in CHECK_EXPLANATIONS
        text = explanation_for(value, "inconsistent", {"check": value})
        assert text
        assert "fraud" not in text.casefold()
        assert "prize" not in text.casefold()
        assert "check" not in text.casefold()


def test_pvalue_before_after_line_matches_the_requested_shape():
    line = before_after_line(
        {
            "check": "pvalue",
            "p_reported": "0.03",
            "p_recomputed": 0.41,
            "statistic": 0.83,
            "df": 28,
            "test": "t",
        },
        "p_value_mismatch",
    )
    assert "Reported p = 0.03" in line
    assert "t(28) = 0.83" in line
    assert "p = 0.41" in line
    assert "→" in line
    assert "recomputed" not in line.casefold()


def test_before_after_lines_do_not_repeat_recomputed():
    from publicpapers.finding_cards import before_after_line
    from publicpapers.service import FINDING_KINDS

    samples = {
        "grim": {"check": "grim", "mean": "4.51", "n": 10},
        "pvalue": {"check": "pvalue", "p_reported": "0.03", "p_recomputed": 0.41, "statistic": 0.83, "df": 28, "test": "t"},
        "arm_sum": {"check": "arm_sum", "parts": ["12", "15"], "total": "30"},
        "effect_ci": {"check": "effect_ci", "estimate": "1.82", "ci_low": "0.91", "ci_high": "1.44"},
    }
    for value, _label in FINDING_KINDS:
        line = before_after_line(samples.get(value, {"check": value}), "inconsistent")
        assert line.casefold().count("recomputed") == 0, line


def test_grim_visual_marks_the_printed_mean_between_possible_means():
    from publicpapers.finding_cards import visual_for

    visual = visual_for({"check": "grim", "mean": "4.51", "n": 10}, "statistically_impossible")
    assert visual is not None
    assert visual["kind"] == "grim_line"
    assert visual["low_label"] == "4.50"
    assert visual["high_label"] == "4.60"
    assert visual["printed_label"] == "4.51"
    assert visual["low_x"] < visual["printed_x"] < visual["high_x"]


def _seed_visual(session):
    now = utcnow()
    paper = _paper(
        session,
        doi="10.9/visual-p",
        title="Sleep restriction and working memory",
        confirmed=True,
        year=2019,
    )
    paper.cited_by_count = 86
    paper.field = "psychology"
    paper.pmcid = "PMC7654321"
    session.add(
        CorpusPaper(
            id=new_id(),
            doi=paper.doi,
            pmcid=paper.pmcid,
            title=paper.title,
            journal="Journal of Sleep Research",
            year=2019,
            field="psychology",
            paper_id=paper.id,
            cited_by_count=86,
            created_at=now,
            updated_at=now,
        )
    )
    item = _confirm_item(
        session,
        paper,
        text="The effect was significant (p = 0.03).",
        label="significance_threshold_mismatch",
        quote="The effect was significant (p = 0.03).",
        evidence={
            "check": "pvalue",
            "p_reported": "0.03",
            "p_recomputed": 0.41,
            "statistic": 0.83,
            "df": 28,
            "test": "t",
            "tails": 2,
        },
        when=now - timedelta(hours=3),
    )
    grim = _confirm_item(
        session,
        paper,
        text="Mean score was 4.51.",
        label="statistically_impossible",
        quote="Mean score was 4.51.",
        evidence={"check": "grim", "consistent": False, "mean": "4.51", "n": 10, "decimal_places": 2},
        when=now - timedelta(hours=2),
        position=1,
    )
    consistent = _confirm_item(
        session,
        paper,
        text="Mean score was 4.50.",
        label="consistent",
        quote="Mean score was 4.50.",
        evidence={"check": "grim", "consistent": True, "mean": "4.50", "n": 10},
        when=now - timedelta(hours=1),
        position=2,
    )
    other = _paper(
        session,
        doi="10.9/visual-b",
        title="Oncology response rates",
        confirmed=True,
        year=2021,
    )
    other.cited_by_count = 12
    other.field = "medicine"
    session.add(
        CorpusPaper(
            id=new_id(),
            doi=other.doi,
            title=other.title,
            journal="Example Oncology",
            year=2021,
            field="medicine",
            paper_id=other.id,
            cited_by_count=12,
            created_at=now,
            updated_at=now,
        )
    )
    arms = _confirm_item(
        session,
        other,
        text="Group counts 12 and 15, total 30.",
        label="arm_sum_mismatch",
        quote="Group counts 12 and 15, total 30.",
        evidence={"check": "arm_sum", "parts": ["12", "15"], "total": "30", "summary": "12 + 15 does not sum to 30."},
        when=now - timedelta(minutes=20),
    )
    hidden = _paper(session, doi="10.9/visual-hidden", title="Unconfirmed queue study", confirmed=False)
    _item(
        session,
        hidden,
        text="Hidden mismatch.",
        label="p_value_mismatch",
        quote="Hidden mismatch.",
        evidence={"check": "pvalue", "p_reported": "0.01", "p_recomputed": 0.4, "statistic": 0.2, "df": 10, "test": "t"},
        when=now,
    )
    session.commit()
    return paper, item, grim, consistent, other, arms, hidden


def test_findings_card_wall_and_list_are_url_driven(client):
    session = client.app.state.Session()
    try:
        paper, item, grim, consistent, other, arms, hidden = _seed_visual(session)
        item_id = item.id
        grim_id = grim.id
    finally:
        session.close()

    cards = client.get("/findings")
    assert cards.status_code == 200
    text = cards.text
    assert 'aria-current="page">Cards</a>' in text
    assert "Sleep restriction and working memory" in text
    assert "Journal of Sleep Research" in text
    assert "Reported p = 0.03" in text
    assert "Ada Smith" not in text
    assert "Mean score was 4.50." not in text
    assert "Unconfirmed queue study" not in text
    assert "fraud" not in text.casefold()
    assert "prize" not in text.casefold()
    assert f'href="/findings/{item_id}"' in text
    assert "of " in text and "items consistent" in text

    listed = client.get("/findings", params={"view": "list", "sort": "citations"})
    assert listed.status_code == 200
    assert 'aria-current="page">List</a>' in listed.text
    assert "<table" in listed.text
    assert 'class="findings-stack"' in listed.text
    assert "Impact" in listed.text
    assert "Sleep restriction and working memory" in listed.text
    assert 'href="/findings?view=list&amp;sort=citations"' in listed.text or "sort=citations" in listed.text

    by_journal = client.get("/findings", params={"journal": "Sleep Research"})
    assert "Sleep restriction and working memory" in by_journal.text
    assert "Oncology response rates" not in by_journal.text

    by_year = client.get("/findings", params={"year": "2021"})
    assert "Oncology response rates" in by_year.text
    assert "Sleep restriction and working memory" not in by_year.text

    by_kind = client.get("/findings", params={"kind": "arm_sum"})
    assert "Oncology response rates" in by_kind.text
    assert "Reported p = 0.03" not in by_kind.text

    search = client.get("/findings", params={"q": "working memory"})
    assert "Sleep restriction and working memory" in search.text
    assert "Oncology response rates" not in search.text

    citations = client.get("/findings", params={"view": "list", "sort": "citations"})
    assert citations.text.index("Sleep restriction and working memory") < citations.text.index("Oncology response rates")

    missing = client.get("/findings", params={"q": "no such title"})
    assert "No confirmed findings match these filters." in missing.text
    del grim_id, consistent, arms, hidden, paper


def test_finding_permalink_share_image_and_home_strip(client):
    session = client.app.state.Session()
    try:
        paper, item, grim, consistent, other, arms, hidden = _seed_visual(session)
        item_id = item.id
        hidden_item = session.query(Item).filter(Item.paper_id == hidden.id).one()
        hidden_id = hidden_item.id
        consistent_id = consistent.id
    finally:
        session.close()

    page = client.get(f"/findings/{item_id}")
    assert page.status_code == 200
    html = page.text
    assert "Reported p = 0.03" in html
    assert "How this was recomputed" in html
    assert "The paper reports p = 0.03." in html
    assert "Share on X" in html
    assert "https://x.com/intent/post?" in html
    assert "Copy link" in html
    assert "Report an issue with this finding" in html
    assert 'property="og:image"' in html
    assert f"/findings/{item_id}/share.png" in html
    assert 'name="twitter:card" content="summary_large_image"' in html
    assert "Ada Smith" not in html
    assert "fraud" not in html.casefold()

    image = client.get(f"/findings/{item_id}/share.png")
    assert image.status_code == 200
    assert image.headers["content-type"].startswith("image/png")
    data = image.content
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    width, height = struct.unpack(">II", data[16:24])
    assert (width, height) == (1200, 630)
    again = client.get(f"/findings/{item_id}/share.png")
    assert again.content == data

    assert client.get(f"/findings/{hidden_id}").status_code == 404
    assert client.get(f"/findings/{consistent_id}").status_code == 404
    assert client.get(f"/findings/{hidden_id}/share.png").status_code == 404

    home = client.get("/")
    assert home.status_code == 200
    assert home.text.index('class="hero"') < home.text.index('id="agent"')
    assert home.text.index('id="agent"') < home.text.index('aria-label="Featured findings"')
    assert home.text.index('aria-label="Featured findings"') < home.text.index('aria-label="How it works"')
    assert home.text.index('aria-label="How it works"') < home.text.index('aria-label="Stats"')
    featured = home.text.split('aria-label="Featured findings"', 1)[1].split('aria-label="How it works"', 1)[0]
    assert "Finding of the week" in featured
    assert "Sleep restriction and working memory" in featured
    assert "inconsistenc" in featured
    assert "Ada Smith" not in featured
    del paper, grim, other, arms


def test_homepage_snapshot_includes_featured_findings(client):
    from publicpapers.homepage import payload_is_complete, reset_homepage_snapshot_cache

    session = client.app.state.Session()
    try:
        _seed_visual(session)
    finally:
        session.close()
    client.app.state.settings.homepage_snapshot_seconds = 1800
    reset_homepage_snapshot_cache()
    home = client.get("/")
    assert home.status_code == 200
    assert "Featured findings" in home.text
    session = client.app.state.Session()
    try:
        from publicpapers.models import HomepageSnapshot

        row = session.get(HomepageSnapshot, "home")
        assert row is not None
        assert payload_is_complete(row.payload)
        assert row.payload["finding_of_the_week"]["title"]
    finally:
        session.close()
