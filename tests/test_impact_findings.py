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
    third = _paper(
        session,
        doi="10.9/visual-c",
        title="Cardiology trial enrollment figures",
        confirmed=True,
        year=2018,
    )
    third.cited_by_count = 41
    third.field = "medicine"
    session.add(
        CorpusPaper(
            id=new_id(),
            doi=third.doi,
            title=third.title,
            journal="Example Cardiology",
            year=2018,
            field="medicine",
            paper_id=third.id,
            cited_by_count=41,
            created_at=now,
            updated_at=now,
        )
    )
    enrollment = _confirm_item(
        session,
        third,
        text="The trial enrolled 120 participants.",
        label="registry_enrollment_mismatch",
        quote="The trial enrolled 120 participants.",
        evidence={
            "check": "trial_registry",
            "enrollment": "120",
            "registry_enrollment": "98",
            "nct_id": "NCT01234567",
        },
        when=now - timedelta(minutes=10),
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
    return paper, item, grim, consistent, other, arms, hidden, third, enrollment


def test_findings_card_wall_and_list_are_url_driven(client):
    session = client.app.state.Session()
    try:
        paper, item, grim, consistent, other, arms, hidden, third, enrollment = _seed_visual(session)
        item_id = item.id
        grim_id = grim.id
    finally:
        session.close()

    cards = client.get("/findings/items")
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

    listed = client.get("/findings/items", params={"view": "list", "sort": "citations"})
    assert listed.status_code == 200
    assert 'aria-current="page">List</a>' in listed.text
    assert "<table" in listed.text
    assert 'class="findings-stack"' in listed.text
    assert "Impact" in listed.text
    assert "Sleep restriction and working memory" in listed.text
    assert 'href="/findings/items?view=list&amp;sort=citations"' in listed.text or "sort=citations" in listed.text

    by_journal = client.get("/findings/items", params={"journal": "Sleep Research"})
    assert "Sleep restriction and working memory" in by_journal.text
    assert "Oncology response rates" not in by_journal.text

    by_year = client.get("/findings/items", params={"year": "2021"})
    assert "Oncology response rates" in by_year.text
    assert "Sleep restriction and working memory" not in by_year.text

    by_kind = client.get("/findings/items", params={"kind": "arm_sum"})
    assert "Oncology response rates" in by_kind.text
    assert "Reported p = 0.03" not in by_kind.text

    search = client.get("/findings/items", params={"q": "working memory"})
    assert "Sleep restriction and working memory" in search.text
    assert "Oncology response rates" not in search.text

    citations = client.get("/findings/items", params={"view": "list", "sort": "citations"})
    assert citations.text.index("Sleep restriction and working memory") < citations.text.index("Oncology response rates")

    missing = client.get("/findings/items", params={"q": "no such title"})
    assert "No confirmed findings match these filters." in missing.text
    del grim_id, consistent, arms, hidden, paper, third, enrollment


def test_finding_permalink_share_image_and_home_strip(client):
    session = client.app.state.Session()
    try:
        paper, item, grim, consistent, other, arms, hidden, third, enrollment = _seed_visual(session)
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
    assert home.text.index('class="hero"') < home.text.index('aria-label="Featured findings"')
    assert home.text.index('aria-label="Featured findings"') < home.text.index('aria-label="How it works"')
    assert home.text.index('aria-label="How it works"') < home.text.index('aria-label="Stats"')
    assert home.text.index(">Leaderboard</h2>") < home.text.index('id="agent"')
    featured = home.text.split('aria-label="Featured findings"', 1)[1].split('aria-label="How it works"', 1)[0]
    assert "Finding of the week" in featured
    assert "Sleep restriction and working memory" in featured
    assert "papers with confirmed issues" in featured
    assert "substantive" in featured
    assert "citation note" in featured
    assert "Ada Smith" not in featured
    assert featured.count('class="impact-card impact-card-compact') == 3
    assert featured.count("Sleep restriction and working memory") == 1
    assert "View finding" in featured
    assert "finding-visual" not in featured
    assert "How this was recomputed" not in featured
    assert "This finding" not in featured
    assert "Study page" not in featured
    assert "How confirmation works" not in home.text
    assert "Reported mean → this mean cannot occur" not in featured
    how = client.get("/how-it-works")
    assert how.status_code == 200
    assert "What the server recomputes" in how.text
    assert "GRIM and GRIMMER for integer data" in how.text
    assert "seeded random-number generator" in how.text
    del paper, grim, other, arms, third, enrollment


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


def test_grim_cards_show_reported_mean_and_n_from_structured_evidence():
    from publicpapers.finding_cards import decorate_card, fill_reported_values

    line = before_after_line({"check": "grim", "mean": "4.51", "n": 10}, "statistically_impossible")
    assert "mean = 4.51" in line
    assert "n = 10" in line
    filled = fill_reported_values({"check": "grim"}, "Mean score was 4.51 with n = 10.")
    assert filled.get("mean") is None
    assert filled.get("n") is None
    card = decorate_card(
        {
            "item_id": "grim-quote",
            "title": "Quoted mean study",
            "label": "statistically_impossible",
            "check": "grim",
            "quote": "Mean score was 4.51 with n = 10.",
            "evidence": {"check": "grim", "consistent": False, "mean": "4.51", "n": 10},
        }
    )
    assert "4.51" in card["before_after"]
    assert "n = 10" in card["before_after"]
    assert "Reported mean →" not in card["before_after"]


def test_featured_selection_skips_grim_without_structured_mean(client):
    from publicpapers.inconsistent import featured_findings
    from tests.test_findings import _paper
    from tests.test_findings_views import _confirm_item

    quote = (
        "Table A3 Descriptive Summary According to M694V Homozygous Status. "
        "M694V Homozygous (−), n = 33 GAD-7 score 10.02 Annual attack number 4.41"
    )
    session = client.app.state.Session()
    try:
        paper = _paper(
            session,
            doi="10.9/anxiety-feature",
            title="Anxiety symptoms in a fever cohort",
            confirmed=True,
        )
        paper.cited_by_count = 9
        item = _confirm_item(
            session,
            paper,
            text=quote,
            label="statistically_impossible",
            quote=quote,
            evidence={"check": "grim", "consistent": False},
            when=utcnow(),
        )
        item.impact_score = 0.99
        session.commit()
        featured = featured_findings(session)
        cards = []
        if featured["finding_of_the_week"]:
            cards.append(featured["finding_of_the_week"])
        cards.extend(featured["featured_findings"])
        assert all(card["item_id"] != item.id for card in cards)
        page = client.get(f"/findings/{item.id}")
        assert page.status_code == 200
        assert "Reported mean = 694" not in page.text
        assert "Reported mean → this mean cannot occur" in page.text
        image = client.get(f"/findings/{item.id}/share.png")
        assert image.status_code == 200
    finally:
        session.close()


def test_grim_cards_do_not_parse_m694v_label_as_a_mean():
    from publicpapers.finding_cards import decorate_card, has_structured_display_values
    from publicpapers.share_image import render_share_png

    quote = (
        "Table A3 Descriptive Summary According to M694V Homozygous Status. "
        "Variable | M694V Homozygous (−), n = 33 | M694V Homozygous (+), n = 5 "
        "GAD-7 score | 10.02 ± 6.11 | 13.60 ± 6.87 "
        "Annual attack number | 4.41 ± 5.33 | 8.60 ± 7.43"
    )
    guessed = decorate_card(
        {
            "item_id": "m694v-guess",
            "title": "Attack-related anticipatory anxiety",
            "label": "statistically_impossible",
            "check": "grim",
            "quote": quote,
            "evidence": {"check": "grim", "consistent": False},
        }
    )
    assert "694" not in guessed["before_after"]
    assert "n = 33" not in guessed["before_after"]
    assert guessed["before_after"] == (
        "Reported mean → this mean cannot occur for integer scores of this sample size"
    )
    assert has_structured_display_values(guessed["evidence"], "statistically_impossible") is False

    structured = decorate_card(
        {
            "item_id": "m694v-structured",
            "title": "Attack-related anticipatory anxiety",
            "label": "statistically_impossible",
            "check": "grim",
            "quote": quote,
            "evidence": {"check": "grim", "consistent": False, "mean": "10.02", "n": 33},
        }
    )
    assert "mean = 10.02" in structured["before_after"]
    assert "n = 33" in structured["before_after"]
    assert "694" not in structured["before_after"]
    assert has_structured_display_values(structured["evidence"], "statistically_impossible") is True
    png = render_share_png(structured)
    assert png.startswith(b"\x89PNG")
    blank = render_share_png(guessed)
    assert blank.startswith(b"\x89PNG")


def test_findings_request_does_not_score_missing_impact_rows(client):
    from publicpapers.inconsistent import refresh_impact_scores

    session = client.app.state.Session()
    try:
        paper, item, grim, consistent, other, arms, hidden, third, enrollment = _seed_visual(session)
        for row in (item, grim, arms, enrollment):
            row.impact_score = None
            row.discrepancy_rel = None
        session.commit()
        item_id = item.id
    finally:
        session.close()

    listed = client.get("/findings/items")
    assert listed.status_code == 200
    session = client.app.state.Session()
    try:
        stored = session.get(Item, item_id)
        assert stored is not None
        assert stored.impact_score is None
        refresh_impact_scores(session, limit=2)
        session.commit()
        scored = session.get(Item, item_id)
        assert scored is not None
        missing = (
            session.query(Item)
            .filter(Item.confirmed_label.is_not(None), Item.impact_score.is_(None), Item.is_hidden_test.is_(False))
            .count()
        )
        assert missing >= 1
    finally:
        session.close()
    del paper, grim, consistent, other, arms, hidden, third, enrollment


def test_share_image_uses_a_real_font_and_a_versioned_cache_key():
    from pathlib import Path

    from publicpapers.share_image import CACHE_PREFIX, _font, cache_key, render_share_png

    assert CACHE_PREFIX == "share/v4"
    assert cache_key("item-1") == "share/v4/item-1.png"
    font = _font(30, bold=True)
    assert getattr(font, "path", None)
    png = render_share_png(
        {
            "title": "Sleep restriction and working memory",
            "journal": "Journal of Sleep Research",
            "year": 2019,
            "before_after": "Reported p = 0.03 → p = 0.41 from t(28) = 0.83",
            "explanation": "The reported p-value does not match the printed test statistic.",
            "cited_by_count": 86,
            "supporters": 6,
        }
    )
    assert png.startswith(b"\x89PNG")
    docker = Path("Dockerfile").read_text()
    assert "fonts-dejavu-core" in docker
