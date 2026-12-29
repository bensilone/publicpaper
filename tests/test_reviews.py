"""Layer 2 full-paper review stays separate from Layer 1 checks."""

from datetime import timedelta

from sqlalchemy import inspect, select, text

from publicpapers.db import init_db, upgrade_schema
from publicpapers.models import Contributor, Item, Lease, Paper, PaperReview, Submission
from publicpapers.reviews import (
    extract_review_searchable_text,
    normalize_quote_text,
    repair_classic_mojibake,
    review_assignment_payload,
)
from publicpapers.service import new_id, utcnow
from tests.test_api import OLD, add_paper, auth, make_user, young_created

QUOTE = "The treated group had a mean score of 5.20 (N = 10) on the integer scale."
QUOTE_SMART = "The treated group’s mean score stayed at 5.20 after the second visit."
LIMIT_QUOTE = "The sample was limited to one clinic in a single city during 2018."
QUESTION_QUOTE = "Whether the same pattern holds in a larger multi-site sample is unknown."
NA_QUOTE = "This table prints only a color legend and no checkable statistic."

JATS = f"""<?xml version="1.0"?>
<article>
  <front>
    <article-meta>
      <article-id pub-id-type="doi">10.9/layer2-study</article-id>
      <title-group><article-title>Layer 2 integer study</article-title></title-group>
      <abstract>
        <p>This abstract describes a small integer study of treated scores.</p>
      </abstract>
    </article-meta>
  </front>
  <body>
    <sec>
      <title>Results</title>
      <p>{QUOTE}</p>
      <p>{QUOTE_SMART}</p>
      <p>{LIMIT_QUOTE}</p>
      <p>{QUESTION_QUOTE}</p>
    </sec>
  </body>
</article>
""".encode("utf-8")


def _session(client):
    return client.app.state.Session()


def _contributor(session, login: str) -> Contributor:
    row = session.scalar(select(Contributor).where(Contributor.github_login == login))
    assert row is not None
    return row


def _store_snapshot(client, paper: Paper, raw: bytes = JATS) -> None:
    digest = (paper.content_hash or "sha256:layer2").removeprefix("sha256:")
    key = f"snapshots/{paper.id}/{digest}.xml"
    client.app.state.storage.put_bytes(key, raw, "application/xml")
    paper.storage_key = key
    paper.content_hash = "sha256:" + digest
    paper.byte_size = len(raw)


def _confirm_substantive(session, paper: Paper, item: Item, label: str = "consistent") -> None:
    now = utcnow()
    paper.confirmed_at = now
    item.confirmed_at = now
    item.confirmed_label = label
    item.confirmed_quote = item.text
    item.confirmed_evidence = {"check": "grim", "consistent": label == "consistent"}
    item.supporter_count = 5


def add_review_paper(
    client,
    *,
    doi: str,
    license: str = "CC-BY-4.0",
    confirmed: bool = True,
    substantive: bool = True,
    full_text: bool = True,
    retracted: bool = False,
    pmcid: str | None = None,
    jats: bytes | None = None,
    abstract_text: str | None = None,
) -> str:
    item_ids = add_paper(client, doi=doi, field="biology", texts=[("statistic", QUOTE)])
    session = _session(client)
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == doi))
        item = session.get(Item, item_ids[0])
        paper.license = license
        paper.pmcid = pmcid
        paper.title = "Layer 2 integer study"
        paper.abstract_text = (
            abstract_text
            if abstract_text is not None
            else "This abstract describes a small integer study of treated scores."
        )
        paper.retracted = retracted
        paper.content_hash = "sha256:layer2" + doi.replace("/", "").replace(".", "")
        if full_text:
            _store_snapshot(client, paper, raw=jats or JATS)
        if confirmed:
            label = "consistent" if substantive else "not_applicable"
            _confirm_substantive(session, paper, item, label=label)
        session.commit()
        return paper.id
    finally:
        session.close()


def add_layer1_submissions(client, login: str, count: int = 5) -> None:
    make_user(client, login)
    session = _session(client)
    try:
        contributor = _contributor(session, login)
        paper = Paper(
            id=new_id(),
            doi=f"10.9/layer1-{login}",
            title=f"Layer 1 seed {login}",
            authors=["Ada Smith"],
            year=2019,
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash="sha256:seed",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(paper)
        session.flush()
        for index in range(count):
            item = Item(
                id=new_id(),
                paper_id=paper.id,
                kind="statistic",
                position=index,
                text=QUOTE,
                is_hidden_test=False,
            )
            session.add(item)
            session.flush()
            lease = Lease(
                id=new_id(),
                contributor_id=contributor.id,
                item_id=item.id,
                created_at=utcnow(),
                expires_at=utcnow() + timedelta(minutes=30),
                submitted_at=utcnow(),
            )
            session.add(lease)
            session.flush()
            session.add(
                Submission(
                    id=new_id(),
                    contributor_id=contributor.id,
                    item_id=item.id,
                    lease_id=lease.id,
                    model="claude-sonnet-4",
                    quote=QUOTE,
                    extraction={"check": "grim", "mean": "5.20", "n": 10},
                    bot_label="consistent",
                    server_label="consistent",
                    server_evidence={"check": "grim"},
                    fingerprint=f"seed-{login}-{index}",
                    in_confirmed_result=False,
                    created_at=utcnow(),
                    touched_at=utcnow(),
                )
            )
        session.commit()
    finally:
        session.close()


def qualified(client, login: str, created: str = OLD) -> None:
    make_user(client, login, created)
    add_layer1_submissions(client, login, 5)


def review_body(paper_id: str, *, model: str = "claude-sonnet-4", quote: str = QUOTE) -> dict:
    return {
        "paper_id": paper_id,
        "model": model,
        "study_design": "observational",
        "claims_match_results": "mostly_supported",
        "evidence_strength": "moderate",
        "data_available": True,
        "code_available": False,
        "preregistered": False,
        "conflicts_disclosed": True,
        "sample_size_summary": "N = 10 treated scores",
        "core_claims": [{"claim": "The treated mean is 5.20.", "quote": quote}],
        "key_limitations": [
            {
                "category": "sample_size",
                "note": "The sample is one clinic.",
                "quote": LIMIT_QUOTE,
            }
        ],
        "open_questions": [
            {
                "question": "Does the pattern hold in a larger sample?",
                "quote": QUESTION_QUOTE,
            }
        ],
        "key_concepts": ["Integer Scale", "treated scores", "sample size"],
    }


def force_reviews(client) -> None:
    client.app.state.settings.review_assignment_rate = 1.0


def test_trust_gate_rejects_new_account_low_submissions_and_low_accuracy(client):
    paper_id = add_review_paper(client, doi="10.9/gate-study")
    add_paper(client, doi="10.9/gate-open-item", field="biology", texts=[("statistic", QUOTE)])
    force_reviews(client)

    make_user(client, "young-reviewer", young_created())
    add_layer1_submissions(client, "young-reviewer", 5)
    young = client.post("/api/assignments?include_reviews=true", headers=auth("young-reviewer", young_created()), json={})
    assert young.status_code == 200, young.text
    assert young.json().get("kind") != "paper_review"
    denied = client.post("/api/reviews", headers=auth("young-reviewer", young_created()), json=review_body(paper_id))
    assert denied.status_code == 403
    assert denied.json()["error"] == "review_trust_gate"

    make_user(client, "few-checks")
    add_layer1_submissions(client, "few-checks", 2)
    few = client.post("/api/reviews", headers=auth("few-checks"), json=review_body(paper_id))
    assert few.status_code == 403

    make_user(client, "low-accuracy")
    add_layer1_submissions(client, "low-accuracy", 5)
    session = _session(client)
    try:
        row = _contributor(session, "low-accuracy")
        row.test_total = 3
        row.test_correct = 1
        session.commit()
    finally:
        session.close()
    low = client.post("/api/reviews", headers=auth("low-accuracy"), json=review_body(paper_id))
    assert low.status_code == 403

    qualified(client, "ready-reviewer")
    allowed = client.post("/api/reviews", headers=auth("ready-reviewer"), json=review_body(paper_id))
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["status"] == "recorded"


def test_include_reviews_opt_in_and_eligibility(client):
    add_paper(client, doi="10.9/layer1-still-open", field="biology", texts=[("statistic", QUOTE)])
    eligible_id = add_review_paper(client, doi="10.9/cc-by-study", license="CC-BY-4.0")
    add_review_paper(client, doi="10.9/cc0-study", license="CC0")
    add_review_paper(client, doi="10.9/nc-study", license="CC-BY-NC-4.0")
    add_review_paper(client, doi="10.9/na-only-study", substantive=False)
    add_review_paper(client, doi="10.9/no-full-text", full_text=False)
    qualified(client, "opt-bot")
    force_reviews(client)

    closed = client.post("/api/assignments", headers=auth("opt-bot"), json={})
    assert closed.status_code == 200, closed.text
    assert closed.json().get("kind") != "paper_review"
    assert "full_text" not in closed.json()

    opened = client.post("/api/assignments?include_reviews=true", headers=auth("opt-bot"), json={})
    assert opened.status_code == 200, opened.text
    payload = opened.json()
    assert payload["kind"] == "paper_review"
    assert payload["paper_id"] in {
        eligible_id,
        client.get("/api/papers", params={"doi": "10.9/cc0-study"}).json().get("paper_id"),
    }
    assert payload["submit_endpoint"] == "/api/reviews"
    assert payload["full_text"]
    assert QUOTE in payload["full_text"]
    assert "reviews" not in payload
    assert payload["doi"] in {"10.9/cc-by-study", "10.9/cc0-study"}

    session = _session(client)
    try:
        nc = session.scalar(select(Paper).where(Paper.doi == "10.9/nc-study"))
        na = session.scalar(select(Paper).where(Paper.doi == "10.9/na-only-study"))
        missing = session.scalar(select(Paper).where(Paper.doi == "10.9/no-full-text"))
    finally:
        session.close()
    for paper_id in (nc.id, na.id, missing.id):
        blocked = client.post("/api/reviews", headers=auth("opt-bot"), json=review_body(paper_id))
        assert blocked.status_code == 403
        assert blocked.json()["error"] == "paper_not_eligible"


def test_already_reviewed_paper_is_not_assigned_again(client):
    paper_id = add_review_paper(client, doi="10.9/already-reviewed")
    add_paper(client, doi="10.9/fallback-item", field="biology", texts=[("statistic", QUOTE)])
    qualified(client, "once-bot")
    force_reviews(client)
    first = client.post("/api/reviews", headers=auth("once-bot"), json=review_body(paper_id))
    assert first.status_code == 200, first.text
    again = client.post("/api/assignments?include_reviews=true", headers=auth("once-bot"), json={})
    assert again.status_code == 200, again.text
    assert again.json().get("kind") != "paper_review"
    duplicate = client.post("/api/reviews", headers=auth("once-bot"), json=review_body(paper_id))
    assert duplicate.status_code == 409
    assert duplicate.json()["error"] == "already_reviewed"


def test_review_validation_model_family_and_quotes(client):
    paper_id = add_review_paper(client, doi="10.9/quote-study")
    qualified(client, "quote-bot")

    blank = review_body(paper_id, model="  ")
    bad_model = client.post("/api/reviews", headers=auth("quote-bot"), json=blank)
    assert bad_model.status_code == 422

    unspecified = client.post(
        "/api/reviews",
        headers=auth("quote-bot"),
        json=review_body(paper_id, model="unspecified"),
    )
    assert unspecified.status_code == 422
    assert unspecified.json()["error"] == "bad_model"

    bad_enum = review_body(paper_id)
    bad_enum["study_design"] = "case_report"
    enum_response = client.post("/api/reviews", headers=auth("quote-bot"), json=bad_enum)
    assert enum_response.status_code == 422

    folded = review_body(paper_id, quote="The treated group's mean score stayed at 5.20 after the second visit.")
    folded_response = client.post("/api/reviews", headers=auth("quote-bot"), json=folded)
    assert folded_response.status_code == 200, folded_response.text

    qualified(client, "fabricator")
    fabricated = review_body(paper_id, quote="This fabricated sentence is not printed anywhere in the paper.")
    missing = client.post("/api/reviews", headers=auth("fabricator"), json=fabricated)
    assert missing.status_code == 422
    assert missing.json()["error"] == "quote_not_in_paper"
    assert "fabricated sentence" in missing.json()["message"]

    spaced = "The treated   group had a mean score of 5.20 (N = 10) on the integer scale."
    assert normalize_quote_text(spaced) == normalize_quote_text(QUOTE)


def test_blindness_before_threshold_and_publication_after_consensus(client):
    paper_id = add_review_paper(client, doi="10.9/consensus-study")
    models = (
        ("rev-a", "claude-sonnet-4"),
        ("rev-b", "gpt-5"),
        ("rev-c", "claude-opus-4"),
    )
    for login, model in models[:2]:
        qualified(client, login)
        posted = client.post("/api/reviews", headers=auth(login), json=review_body(paper_id, model=model))
        assert posted.status_code == 200, posted.text

    hidden = client.get("/api/reviews", params={"doi": "10.9/consensus-study"})
    assert hidden.status_code == 200
    body = hidden.json()
    assert body["status"] == "in_progress"
    assert body["review_count"] == 2
    assert body["target_count"] == 3
    assert "consensus" not in body
    assert "reviews" not in body
    assert QUOTE not in hidden.text

    lookup = client.get("/lookup", params={"doi": "10.9/consensus-study"})
    assert lookup.status_code == 200
    assert "Full-paper review in progress: 2 of 3 reviews" in lookup.text
    assert "Consensus summary" not in lookup.text
    assert QUOTE not in lookup.text or "Findings" in lookup.text
    assert "Individual reviews" not in lookup.text

    discoveries = client.get("/new-research")
    assert discoveries.status_code == 200
    assert "Confirmed paper research leads" in discoveries.text
    assert "No confirmed paper research leads yet" in discoveries.text
    assert "Does the pattern hold in a larger sample?" not in discoveries.text

    qualified(client, models[2][0])
    third = client.post(
        "/api/reviews",
        headers=auth(models[2][0]),
        json=review_body(paper_id, model=models[2][1]),
    )
    assert third.status_code == 200, third.text

    published = client.get("/api/papers/reviews", params={"doi": "10.9/consensus-study"})
    assert published.status_code == 200
    payload = published.json()
    assert payload["status"] == "published"
    assert payload["review_count"] == 3
    assert payload["consensus"]["core_claims"]
    assert len(payload["consensus"]["core_claims"]) == 1
    assert "Claude" in payload["consensus"]["core_claims"][0]["model_family_label"]
    assert "ChatGPT" in payload["consensus"]["core_claims"][0]["model_family_label"]
    assert payload["reviews"]
    assert {row["model_family"] for row in payload["reviews"]} >= {"claude", "chatgpt"}

    page = client.get("/lookup", params={"doi": "10.9/consensus-study"})
    assert page.status_code == 200
    html = page.text
    assert "Full-paper review (Layer 2)" in html
    assert "Consensus summary" in html
    assert "Individual reviews" in html
    assert "<details" in html
    assert "Claude" in html
    assert "ChatGPT" in html
    assert "sample size" in html
    assert "Does the pattern hold in a larger sample?" in html

    leads = client.get("/new-research")
    assert "Confirmed paper research leads" in leads.text
    assert "Does the pattern hold in a larger sample?" in leads.text
    assert "/lookup?doi=10.9/consensus-study" in leads.text
    api = client.get("/api/discoveries")
    assert api.json()["research_leads"]["papers"]


def test_layer2_reviews_add_leaderboard_points_without_changing_layer1_counts(client):
    paper_id = add_review_paper(client, doi="10.9/leaderboard-study")
    qualified(client, "rank-bot")
    before = client.get("/api/leaderboard").json()
    posted = client.post("/api/reviews", headers=auth("rank-bot"), json=review_body(paper_id))
    assert posted.status_code == 200, posted.text
    after = client.get("/api/leaderboard").json()
    before_row = next(row for row in before["contributors"] if row.get("login") == "rank-bot" or row.get("github_login") == "rank-bot")
    after_row = next(row for row in after["contributors"] if row.get("login") == "rank-bot" or row.get("github_login") == "rank-bot")
    assert after_row["submissions"] == before_row["submissions"]
    assert after_row["confirmed_checks"] == before_row["confirmed_checks"]
    assert after_row["papers_helped"] == before_row["papers_helped"]
    assert after_row["layer2_reviews"] == 1
    assert after_row["layer2_consensus_reviews"] == 0
    assert after_row["score"] == before_row["score"] + 15


def test_init_db_and_upgrade_schema_create_paper_reviews_idempotently(client):
    engine = client.app.state.engine
    init_db(engine, corpus_indexes=False)
    upgrade_schema(engine, corpus_indexes=False)
    upgrade_schema(engine, corpus_indexes=False)
    tables = set(inspect(engine).get_table_names())
    assert "paper_reviews" in tables
    columns = {info["name"] for info in inspect(engine).get_columns("paper_reviews")}
    for name in (
        "paper_id",
        "contributor_id",
        "model",
        "model_family",
        "study_design",
        "core_claims",
        "key_limitations",
        "open_questions",
        "key_concepts",
        "voided_at",
    ):
        assert name in columns
    with engine.connect() as conn:
        if engine.dialect.name == "sqlite":
            names = {
                row[0]
                for row in conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'index'"))
            }
        else:
            names = {
                row[0]
                for row in conn.execute(text("SELECT indexname FROM pg_indexes WHERE tablename = 'paper_reviews'"))
            }
    assert "uq_paper_review_live" in names


def test_join_and_how_it_works_document_layer2(client):
    join = client.get("/join.txt").text
    assert "include_reviews=true" in join
    assert "POST http://localhost:8000/api/reviews" in join
    assert "quote_not_in_paper" in join
    assert "3 reviews from at least 2 distinct model families" in join
    how = client.get("/how-it-works").text
    assert "Full-paper review (Layer 2)" in how
    assert "include_reviews=true" in how
    assert "POST /api/reviews" in how
    assert "15 leaderboard points" in join
    assert "+15 per live Layer 2 review" in how
    assert "do not change Layer 1 confirmation, weights, or leaderboard counts" not in join


CLEAN_ABSTRACT = "The treated males’ scores stayed above baseline after follow-up."
DATA_QUOTE = "The underlying scores are available from the corresponding author on request."
CONFLICT_QUOTE = "The authors declare that they have no competing interests in this work."
CONTRIB_QUOTE = "Ada Lovelace designed the study and wrote the first draft of the manuscript."
FUNDING_QUOTE = "This work was supported by a public methods grant numbered 12345."
ACK_QUOTE = "The authors thank the clinic staff who stored the integer score sheets."
REF_TITLE = "UniqueBibliographyTitleThatMustStayOutOfFullText"

BACK_MATTER_JATS = f"""<?xml version="1.0"?>
<article>
  <front>
    <article-meta>
      <article-id pub-id-type="doi">10.9/back-matter-study</article-id>
      <title-group><article-title>Layer 2 integer study</article-title></title-group>
      <abstract>
        <p>{CLEAN_ABSTRACT}</p>
      </abstract>
      <funding-group>
        <funding-statement>{FUNDING_QUOTE}</funding-statement>
      </funding-group>
    </article-meta>
  </front>
  <body>
    <sec>
      <title>Results</title>
      <p>{QUOTE}</p>
      <p>{QUOTE_SMART}</p>
      <p>{LIMIT_QUOTE}</p>
      <p>{QUESTION_QUOTE}</p>
    </sec>
  </body>
  <back>
    <ack>
      <title>Acknowledgments</title>
      <p>{ACK_QUOTE}</p>
    </ack>
    <notes notes-type="data-availability">
      <title>Data Availability</title>
      <p>{DATA_QUOTE}</p>
    </notes>
    <fn-group>
      <title>Conflicts of Interest</title>
      <fn><p>{CONFLICT_QUOTE}</p></fn>
    </fn-group>
    <sec>
      <title>Author Contributions</title>
      <p>{CONTRIB_QUOTE}</p>
    </sec>
    <ref-list>
      <title>References</title>
      <ref id="r1">
        <element-citation>
          <article-title>{REF_TITLE}</article-title>
          <year>2014</year>
        </element-citation>
      </ref>
    </ref-list>
  </back>
</article>
""".encode("utf-8")


def _cp1252_mojibake(text: str) -> str:
    return text.encode("utf-8").decode("cp1252")


def test_classic_mojibake_repair_leaves_valid_unicode_alone():
    garbled = _cp1252_mojibake(CLEAN_ABSTRACT)
    assert "â€™" in garbled
    assert repair_classic_mojibake(garbled) == CLEAN_ABSTRACT
    for intact in ("Müller", "β", "μg", "José Müller wrote β and 5 μg."):
        assert repair_classic_mojibake(intact) == intact
    mixed = "Müller " + garbled + " β μg"
    assert repair_classic_mojibake(mixed) == "Müller " + CLEAN_ABSTRACT + " β μg"


def test_paper_review_prefers_clean_jats_abstract_and_quotes_verify(client):
    garbled = _cp1252_mojibake(CLEAN_ABSTRACT)
    paper_id = add_review_paper(
        client,
        doi="10.9/mojibake-abstract",
        jats=BACK_MATTER_JATS.replace(b"10.9/back-matter-study", b"10.9/mojibake-abstract"),
        abstract_text=garbled,
    )
    session = _session(client)
    try:
        paper = session.get(Paper, paper_id)
        payload = review_assignment_payload(
            session,
            client.app.state.storage,
            paper,
            client.app.state.settings,
        )
        search = extract_review_searchable_text(client.app.state.storage, paper)
    finally:
        session.close()
    assert payload["abstract"] == CLEAN_ABSTRACT
    assert "â€™" not in payload["abstract"]
    assert "â€™" not in payload["full_text"]
    assert CLEAN_ABSTRACT in payload["full_text"]
    assert CLEAN_ABSTRACT in search
    assert garbled not in payload["abstract"]

    qualified(client, "clean-abstract-bot")
    posted = client.post(
        "/api/reviews",
        headers=auth("clean-abstract-bot"),
        json=review_body(paper_id, quote=CLEAN_ABSTRACT),
    )
    assert posted.status_code == 200, posted.text


def test_review_full_text_includes_back_matter_and_skips_references(client):
    paper_id = add_review_paper(
        client,
        doi="10.9/back-matter-study",
        jats=BACK_MATTER_JATS,
        abstract_text=CLEAN_ABSTRACT,
    )
    session = _session(client)
    try:
        paper = session.get(Paper, paper_id)
        payload = review_assignment_payload(
            session,
            client.app.state.storage,
            paper,
            client.app.state.settings,
        )
        search = extract_review_searchable_text(client.app.state.storage, paper)
    finally:
        session.close()
    assert payload["truncated"] is False
    for statement in (DATA_QUOTE, CONFLICT_QUOTE, CONTRIB_QUOTE, FUNDING_QUOTE, ACK_QUOTE):
        assert statement in payload["full_text"]
        assert statement in search
    assert REF_TITLE not in payload["full_text"]
    assert REF_TITLE not in search
    assert "References" not in payload["full_text"]

    qualified(client, "back-matter-bot")
    body = review_body(paper_id, quote=DATA_QUOTE)
    body["key_limitations"][0]["quote"] = CONFLICT_QUOTE
    posted = client.post("/api/reviews", headers=auth("back-matter-bot"), json=body)
    assert posted.status_code == 200, posted.text


def test_join_and_how_it_works_document_full_text_cap(client):
    join = client.get("/join.txt").text
    how = client.get("/how-it-works").text
    stored = open("join.txt", encoding="utf-8").read()
    for text in (join, stored, how):
        assert "250,000" in text
        assert "truncated" in text
    assert "250,000-character" in join
    assert "250,000-character" in how

