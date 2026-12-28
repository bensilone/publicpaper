"""Collapsible substantive flags and HTML rendering of pipe-delimited tables."""

from datetime import timedelta

from publicpapers.presentation import parse_pipe_table, present_findings
from publicpapers.service import utcnow
from tests.test_findings import _paper
from tests.test_findings_views import _confirm_item

TABLE9 = """Table 9
One-tailed t-test results comparing proportion of initial saccades on target-absent trials to chance in Experiment 3
Stimulus type | Object type | Critical distractor distance | Test | Statistic | df | p-value | Effect size
Real-world objects | Rotated target distractor | 15° | Student | 4.06 | 22 | <.001 | 0.85
 |  | 30° | Student | 1.88 | 22 | .04 | 0.39
The effect size reported for a Student's t-test was Cohen's d."""

TABLE9_INLINE = (
    "Table 1. Model fit | Measure | Value | RMSE | 0.42 | R² | 0.81"
)

TABLE_MULTILINE = "Model fit\nRMSE | 0.42\nR² | 0.81"

XSS_TABLE = "Table 1\nMeasure | Value\n<script>alert(1)</script> | 0.42\n<img src=x onerror=alert(1)> | 0.81"


def test_parse_multiline_pipe_table_keeps_caption_headers_and_notes():
    parsed = parse_pipe_table(TABLE9)
    assert parsed is not None
    assert parsed["caption"].startswith("Table 9 — One-tailed t-test results")
    assert parsed["headers"][0] == "Stimulus type"
    assert parsed["headers"][-1] == "Effect size"
    assert parsed["rows"][0][3] == "Student"
    assert parsed["rows"][1][:3] == ["", "", "30°"]
    assert parsed["notes"][0].startswith("The effect size reported")
    assert parsed["summary"].startswith("Table 9 — One-tailed t-test results")


def test_parse_caption_prefixed_and_model_fit_tables():
    multiline = parse_pipe_table(TABLE_MULTILINE)
    assert multiline is not None
    assert multiline["caption"] == "Model fit"
    assert multiline["rows"] == [["RMSE", "0.42"], ["R²", "0.81"]]

    inline = parse_pipe_table(TABLE9_INLINE)
    assert inline is not None
    assert inline["caption"] == "Table 1. Model fit"
    assert inline["headers"] == ["Measure", "Value"]
    assert inline["rows"] == [["RMSE", "0.42"], ["R²", "0.81"]]


def test_parse_pipe_table_falls_back_for_plain_text():
    assert parse_pipe_table("The printed mean was 4.50 with n = 10.") is None
    assert parse_pipe_table("A single clause | with one pipe.") is None
    assert parse_pipe_table("") is None
    payload = present_findings(
        [{"kind": "statistic", "quote": "Mean 4.50 | n 10", "label": "consistent"}]
    )
    assert payload["findings"][0]["table"] is None


def _seed_table_flag_paper(session, *, doi, title, quote, label="p_value_mismatch"):
    paper = _paper(session, doi=doi, title=title, confirmed=True)
    paper.authors = ["Table Author"]
    paper.field = "biology"
    when = utcnow() - timedelta(minutes=5)
    _confirm_item(
        session,
        paper,
        text=quote,
        label=label,
        quote=quote,
        evidence={"check": "pvalue", "consistent": False, "summary": "Recomputed each row in the submission."},
        when=when,
        kind="table",
    )
    _confirm_item(
        session,
        paper,
        text=TABLE_MULTILINE,
        label="consistent",
        quote=TABLE_MULTILINE,
        evidence={"check": "pvalue", "consistent": True},
        when=when + timedelta(minutes=1),
        position=1,
        kind="table",
    )
    session.commit()
    return paper


def test_findings_and_lookup_collapse_table_flags_and_render_html_tables(client):
    session = client.app.state.Session()
    try:
        _seed_table_flag_paper(
            session,
            doi="10.9/table-flag-fold",
            title="Table flag fold study",
            quote=TABLE9,
        )
    finally:
        session.close()

    findings = client.get("/findings")
    assert findings.status_code == 200
    text = findings.text
    assert "finding-fold finding-fold-flagged" in text
    assert "<details" in text
    assert "Reported p-value does not match the test statistic" in text
    assert "Table 9 — One-tailed t-test results" in text
    assert 'class="finding-table"' in text
    assert "<table>" in text
    assert "<thead>" in text
    assert "Stimulus type" in text
    assert "finding-table-wrap" in text
    css = client.get("/static/style.css").text
    assert "overflow-x: auto" in css
    assert ".finding-table-wrap" in css
    assert "min-width: 0" in css
    # Collapsed summary stays visible; the long pipe dump is not the summary line.
    summary_html = text.split("finding-fold-flagged", 1)[1].split("</summary>", 1)[0]
    assert "Reported p-value does not match the test statistic" in summary_html
    assert "Table 9 — One-tailed t-test results" in summary_html
    assert "Real-world objects | Rotated target distractor" not in summary_html
    assert "fraud" not in text.casefold()
    assert "PublicPapers" not in text

    items = client.get("/findings", params={"view": "items", "kind": "pvalue"})
    assert items.status_code == 200
    assert "finding-fold" in items.text
    assert 'class="finding-table"' in items.text
    assert "<th>Stimulus type</th>" in items.text

    home = client.get("/")
    recent = home.text.split('aria-label="Recent findings"', 1)[1].split('aria-label="Leaderboard"', 1)[0]
    assert "Table flag fold study" in recent
    assert "finding-fold" not in recent
    assert 'class="finding-table"' not in recent
    assert "<details" not in recent

    lookup = client.get("/lookup", params={"doi": "10.9/table-flag-fold"})
    assert lookup.status_code == 200
    html = lookup.text
    assert "finding-fold finding-fold-flagged" in html
    assert "Reported p-value does not match the test statistic" in html
    assert "Table 9 — One-tailed t-test results" in html
    assert 'class="finding-table"' in html
    assert "<th>p-value</th>" in html
    assert "The effect size reported" in html
    assert "1 consistent item" in html
    consistent_html = html.split("1 consistent item", 1)[1]
    assert 'class="finding-table"' in consistent_html
    assert "RMSE" in consistent_html


def test_inline_table_and_plain_text_fallback_render_on_findings(client):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/inline-table", title="Inline table study", confirmed=True)
        when = utcnow()
        _confirm_item(
            session,
            paper,
            text=TABLE9_INLINE,
            label="consistent",
            quote=TABLE9_INLINE,
            evidence={"check": "pvalue", "consistent": True},
            when=when,
            kind="table",
        )
        _confirm_item(
            session,
            paper,
            text="Printed values only, with no table grid.",
            label="consistent",
            quote="Printed values only, with no table grid.",
            evidence={"check": "pvalue", "consistent": True},
            when=when + timedelta(minutes=1),
            position=1,
            kind="table",
        )
        session.commit()
    finally:
        session.close()

    html = client.get("/lookup", params={"doi": "10.9/inline-table"}).text
    assert 'class="finding-table"' in html
    assert "<th>Measure</th>" in html
    assert "<td>RMSE</td>" in html
    assert "Printed values only, with no table grid." in html
    assert "finding-table-fallback" in html

    findings = client.get("/findings").text
    assert "<th>Measure</th>" in findings
    items = client.get("/findings", params={"view": "items"}).text
    assert "<td>0.42</td>" in items


def test_table_cells_are_escaped_on_public_pages(client):
    session = client.app.state.Session()
    try:
        paper = _paper(session, doi="10.9/xss-table", title="Escaped table study", confirmed=True)
        _confirm_item(
            session,
            paper,
            text=XSS_TABLE,
            label="consistent",
            quote=XSS_TABLE,
            evidence={"check": "pvalue", "consistent": True},
            when=utcnow(),
            kind="table",
        )
        session.commit()
    finally:
        session.close()

    for path, params in (
        ("/findings", None),
        ("/findings", {"view": "items"}),
        ("/lookup", {"doi": "10.9/xss-table"}),
    ):
        page = client.get(path, params=params)
        assert page.status_code == 200
        body = page.text
        assert "<script>alert(1)</script>" not in body
        assert "<img src=x onerror=alert(1)>" not in body
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
        assert "&lt;img src=x onerror=alert(1)&gt;" in body
        assert 'class="finding-table"' in body

    home = client.get("/")
    assert home.status_code == 200
    assert "Escaped table study" in home.text
    assert "<script>alert(1)</script>" not in home.text
    assert "<img src=x onerror=alert(1)>" not in home.text
    assert 'class="finding-table"' not in home.text
    assert "<details" not in home.text.split('aria-label="Recent findings"', 1)[1].split('aria-label="Leaderboard"', 1)[0]
