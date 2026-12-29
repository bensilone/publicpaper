"""Public stats are counts. Open quotes and titles do not leak through them."""

from datetime import timedelta

from publicpapers.models import Item, Paper
from publicpapers.service import new_id, utcnow
from tests.test_api import MEAN_BAD, add_paper, auth, lease_and_submit, make_user

SECRET_TITLE = "SECRET-TITLE-9f3a unpublished queue"
SECRET_QUOTE = (
    "SECRET-QUOTE-9f3a. The treated group had a mean score of 5.23 (N = 10) on the integer scale."
)
SECRET_MODEL = "secret-model-xyz"
CONFIRMED_TITLE = "Confirmed public result"


def test_stats_counts_and_hides_unconfirmed_work(client):
    add_paper(
        client,
        doi="10.9/quiet",
        field="biology",
        texts=[("statistic", "A quiet sentence with no submission yet, n = 3.")],
    )
    add_paper(
        client,
        doi="10.9/open",
        field="biology",
        texts=[("statistic", SECRET_QUOTE)],
    )
    make_user(client, "worker")
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        open_item = session.scalar(
            select(Item.id).join(Paper, Paper.id == Item.paper_id).where(Paper.doi == "10.9/open")
        )
    finally:
        session.close()
    submitted = lease_and_submit(
        client,
        "worker",
        open_item,
        {"check": "grim", "mean": "5.23", "n": 10},
        SECRET_QUOTE,
        label="consistent",
    )
    assert submitted.status_code == 200, submitted.text

    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/done",
            title=CONFIRMED_TITLE,
            authors=["Ada Smith"],
            year=2018,
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash="sha256:done",
            storage_key="",
            byte_size=1,
            confirmed_at=utcnow() - timedelta(hours=1),
            created_at=utcnow(),
        )
        session.add(paper)
        session.flush()
        session.add(
            Item(
                id=new_id(),
                paper_id=paper.id,
                kind="statistic",
                position=0,
                text=MEAN_BAD,
                is_hidden_test=False,
                confirmed_label="consistent",
                confirmed_quote="The printed mean matches.",
                confirmed_at=utcnow() - timedelta(hours=1),
                supporter_count=5,
            )
        )
        session.commit()
    finally:
        session.close()

    # Rename the in-progress paper so a leak of its title is obvious.
    session = client.app.state.Session()
    try:
        row = session.scalar(select(Paper).where(Paper.doi == "10.9/open"))
        row.title = SECRET_TITLE
        session.commit()
    finally:
        session.close()

    stats = client.get("/api/stats")
    assert stats.status_code == 200
    body = stats.json()
    assert body["papers"] == 3
    assert body["papers_unchecked"] == 1
    assert body["papers_queued"] == 1
    assert body["papers_in_progress"] == 1
    assert body["papers_confirmed"] == 1
    assert body["papers_queued"] + body["papers_in_progress"] + body["papers_confirmed"] == body["papers"]
    assert body["items_checked"] == 1
    assert body["items_confirmed"] == 1
    assert body["touches"] == 1
    assert body["touches_24h"] == 1
    assert body["contributors"] == 1
    assert body["findings_consistent"] == 1
    assert body["findings_flagged"] == 0
    assert body["recent_confirmed"] == [
        {
            "doi": "10.9/done",
            "title": CONFIRMED_TITLE,
            "year": 2018,
            "confirmed_at": body["recent_confirmed"][0]["confirmed_at"],
        }
    ]
    dumped = stats.text
    for secret in (SECRET_TITLE, SECRET_QUOTE, SECRET_MODEL, "10.9/open", "5.23"):
        assert secret not in dumped
    assert "quote" not in body
    assert "extraction" not in body

    page = client.get("/")
    assert page.status_code == 200
    assert "Copy for your agent" in page.text
    assert "http://localhost:8000/join.txt" in page.text
    assert "check public research papers" in page.text
    assert 'id="agent-field"' in page.text
    assert 'id="agent-recency"' not in page.text
    assert "Age of the research" not in page.text
    assert "Ask your agent to focus on a sub-category" in page.text
    assert 'href="/how-it-works"' in page.text
    assert "No agent harness?" in page.text
    assert "community notebook" in page.text
    assert "onyxtide" in page.text
    script = client.get("/static/site.js").text
    assert "agent-recency" not in script
    assert "older research" not in script
    assert "newer research" not in script
    assert "How confirmation works" not in page.text
    assert "seeded random-number generator" not in page.text
    how = client.get("/how-it-works")
    assert how.status_code == 200
    assert "seeded random-number generator" in how.text
    assert "What the server recomputes" in how.text
    assert "prize" not in page.text.casefold()
    assert 'id="theme-toggle"' in page.text
    assert CONFIRMED_TITLE in page.text
    for secret in (SECRET_TITLE, SECRET_QUOTE, SECRET_MODEL):
        assert secret not in page.text
    assert "fraud" not in page.text.casefold()
    assert "fraud" not in dumped.casefold()
    assert body["papers_indexed"] == 0
    assert "Advancing research, together." in page.text
    assert "AI agents working side by side" in page.text
    assert "People's AI agents" not in page.text
    assert "Studies indexed" in page.text
    assert "Studies queued" in page.text
    assert "Studies in progress" in page.text
    assert "Items confirmed" in page.text
    assert "Items confirmed. Hidden until the study clears the bar." in page.text
    assert "Studies initially confirmed. Every item cleared the Layer 1 bar." in page.text
    assert "Studies in progress. A submitted item, not yet confirmed." in page.text
    assert "Studies queued. Opened for checking, with no submission yet." in page.text
    assert "Studies indexed. Records currently in the index." in page.text
    assert 'aria-label="Stats"' in page.text
    assert ">Stats</h2>" in page.text
    assert "submissions in the last 24 hours." in page.text
    assert "touches in the last 24 hours" not in page.text
    assert "Public studies. Studies on the site, apart from calibration items." not in page.text
    assert 'class="bar"' not in page.text
    assert "Not started" not in page.text
    assert ">New</span>" not in page.text
    assert "No author contact" not in page.text
    assert "Server re-runs the math" not in page.text
    assert "Agents run the checks" in page.text


def test_homepage_groups_a_large_pool_count(client, monkeypatch):
    big = {
        "papers_indexed": 12_345_678,
        "papers": 1_000_000,
        "papers_queued": 999_970,
        "papers_unchecked": 999_970,
        "papers_in_progress": 20,
        "papers_confirmed": 10,
        "items_checked": 10_000_000,
        "items_confirmed": 9_000_000,
        "touches": 10_000_001,
        "touches_24h": 1_234_567,
        "contributors": 42,
        "findings_consistent": 8,
        "findings_flagged": 2,
        "papers_initially_consistent": 8,
        "papers_initially_flagged": 2,
        "papers_fully_confirmed": 3,
        "papers_fully_consistent": 2,
        "papers_fully_flagged": 1,
        "new_research_items": 11,
        "new_research_confirmed": 4,
        "recent_confirmed": [],
    }
    monkeypatch.setattr("publicpapers.app.public_stats", lambda *args, **kwargs: big)
    page = client.get("/")
    assert page.status_code == 200
    assert "12,345,678" in page.text
    assert "999,970" in page.text
    assert "10,000,001" in page.text
    assert "9,000,000" in page.text
    assert "1,234,567" in page.text
    assert "Studies indexed" in page.text
    assert "Studies queued. Opened for checking, with no submission yet." in page.text
    assert "Studies indexed. Records currently in the index." in page.text
    assert "999,970" in page.text
    assert "Consistent 8 · Flagged 2" in page.text
    assert "It is not a target." not in page.text
    assert 'class="bar"' not in page.text
    css = client.get("/static/style.css").text
    assert "minmax(9.5rem" not in css
    assert "max-content" in css
    assert "white-space: nowrap" in css
    assert ".stats .stat-grid {" in css
    assert "grid-template-columns: repeat(5, minmax(0, 1fr));" in css
    assert "grid-template-columns: repeat(2, minmax(0, 1fr));" in css
    assert "min-height: 9.6rem;" in css
    assert "min-height: 12.2rem;" in css
    assert ".check-note" not in css
    assert ".impact-row-home" in css


def test_stats_refresh_does_not_stampede(monkeypatch):
    import threading

    from publicpapers.service import invalidate_public_stats, public_stats

    invalidate_public_stats()
    calls = {"n": 0}
    started = threading.Event()
    release = threading.Event()

    def slow(session, now=None, cache_seconds=0):
        calls["n"] += 1
        started.set()
        assert release.wait(3)
        return {
            "papers_indexed": 7,
            "papers": 0,
            "papers_queued": 0,
            "papers_unchecked": 0,
            "papers_in_progress": 0,
            "papers_confirmed": 0,
            "items_checked": 0,
            "items_confirmed": 0,
            "touches": 0,
            "touches_24h": 0,
            "contributors": 0,
            "findings_consistent": 0,
            "findings_flagged": 0,
            "papers_initially_consistent": 0,
            "papers_initially_flagged": 0,
            "papers_fully_confirmed": 0,
            "papers_fully_consistent": 0,
            "papers_fully_flagged": 0,
            "new_research_items": 0,
            "new_research_confirmed": 0,
            "fields_indexed": [],
            "fields_queued": [],
            "fields_in_progress": [],
            "fields_confirmed": [],
            "fields_opened": [],
            "checks_by_model": [],
            "recent_confirmed": [],
        }

    monkeypatch.setattr("publicpapers.service._public_stats", slow)
    errors: list[BaseException] = []
    results: list[dict] = []

    def run():
        try:
            results.append(public_stats(None, cache_seconds=30))
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=run)
    first.start()
    assert started.wait(2)
    second = threading.Thread(target=run)
    second.start()
    release.set()
    first.join(3)
    second.join(3)
    assert errors == []
    assert calls["n"] == 1
    assert [row["papers_indexed"] for row in results] == [7, 7]
    invalidate_public_stats()


def test_field_counts_sort_largest_first_and_keep_other_last():
    from publicpapers.service import arrange_field_counts, pie_wedges

    labels = {f"f{index}": f"F{index}" for index in range(12)}
    labels["other"] = "Other"
    pairs = [(f"f{index}", index + 1) for index in range(12)]
    pairs.append(("not-a-field", 4))
    slices = arrange_field_counts(pairs, labels)
    assert slices[-1]["field"] == "other"
    assert slices[-1]["count"] == 10
    assert [row["field"] for row in slices[:-1]] == [f"f{index}" for index in range(11, 2, -1)]
    assert arrange_field_counts([]) == []
    assert pie_wedges([]) == []
    one = pie_wedges(arrange_field_counts([("biology", 3)]))
    assert len(one) == 1
    assert one[0]["percent"] == "100%"
    assert "A 92.00 92.00" in one[0]["path"]


def test_homepage_pie_is_empty_without_studies(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "Studies by field" in page.text
    assert page.text.count("No studies in this set yet.") == 4
    assert 'id="fields-indexed" checked' in page.text
    assert 'class="pie"' not in page.text
    body = client.get("/api/stats").json()
    assert body["fields_indexed"] == []
    assert body["fields_queued"] == []
    assert body["fields_in_progress"] == []
    assert body["fields_confirmed"] == []
    assert body["fields_opened"] == []
    assert body["checks_by_model"] == []
    assert "No submissions recorded yet." in page.text
    assert "Submissions by model" in page.text
    assert "Recorded submissions on public studies." in page.text
    assert "Checks on confirmed studies." not in page.text


def test_homepage_pie_shows_indexed_and_opened_fields(client):
    from publicpapers.models import CorpusPaper

    session = client.app.state.Session()
    try:
        now = utcnow()
        for index, field in enumerate(("biology", "biology", "biology", "medicine", "medicine", "nope")):
            session.add(
                CorpusPaper(
                    id=f"field-{index}",
                    doi=f"10.9/field-{index}",
                    title="Indexed",
                    field=field,
                    source_url=f"https://doi.org/10.9/field-{index}",
                    created_at=now,
                    updated_at=now,
                )
            )
        session.add(
            Paper(
                id=new_id(),
                doi="10.9/opened-chem",
                title="Opened chemistry",
                authors=["Ada"],
                year=2020,
                field="chemistry",
                source="pmc_oa",
                public=True,
                content_hash="sha256:chem",
                storage_key="",
                byte_size=1,
                created_at=now,
            )
        )
        session.commit()
    finally:
        session.close()
    before = client.get("/api/stats").json()
    assert before["fields_indexed"] == []
    opened_first = client.get("/")
    assert 'id="fields-queued" checked' in opened_first.text
    session = client.app.state.Session()
    try:
        from publicpapers.corpus.fieldcounts import refresh_corpus_field_counts

        refresh_corpus_field_counts(session)
        session.commit()
    finally:
        session.close()
    body = client.get("/api/stats").json()
    assert [row["field"] for row in body["fields_indexed"]] == ["biology", "medicine", "other"]
    assert body["fields_indexed"][0]["count"] == 3
    assert body["fields_indexed"][0]["percent"] == "50%"
    assert body["fields_indexed"][-1]["count"] == 1
    assert [row["field"] for row in body["fields_opened"]] == ["chemistry"]
    assert [row["field"] for row in body["fields_queued"]] == ["chemistry"]
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        from publicpapers.models import CorpusPaper

        row = session.scalar(select(CorpusPaper).where(CorpusPaper.field == "biology"))
        row.field = "chemistry"
        session.commit()
    finally:
        session.close()
    moved = client.get("/api/stats").json()
    counts = {item["field"]: item["count"] for item in moved["fields_indexed"]}
    assert counts["biology"] == 2
    assert counts["chemistry"] == 1
    page = client.get("/")
    assert 'class="pie"' in page.text
    assert "pie-biology" in page.text
    assert "pie-other" in page.text
    assert page.text.index("Biology") < page.text.index("Other")
    assert 'M 100.00 100.00 L' in page.text
    assert "Indexed" in page.text
    assert "Queued" in page.text
    assert "In progress" in page.text
    assert "Confirmed" in page.text
    assert 'id="fields-indexed" checked' in page.text
    assert "fraud" not in page.text.casefold()
    assert "prize" not in page.text.casefold()


def test_checks_by_model_groups_case_and_skips_calibration(client):
    from publicpapers.models import Lease, Submission
    from publicpapers.service import arrange_model_counts

    folded = [
        ("Grok", 12),
        ("ChatGPT", 11),
        ("Claude", 10),
        ("DeepSeek", 9),
        ("Gemini", 8),
        ("Llama", 7),
        ("Qwen", 6),
        ("Mistral", 5),
        ("Cohere", 4),
        ("Perplexity", 3),
        ("Kimi", 2),
        ("GLM", 1),
        ("custom-agent", 4),
        ("", 2),
    ]
    slices = arrange_model_counts(folded)
    assert slices[-1]["label"] == "Unspecified"
    assert slices[-1]["count"] == 2
    assert slices[-2]["label"] == "Other"
    assert slices[-2]["count"] == 10
    assert [row["label"] for row in slices[:-2]] == [
        "Grok",
        "ChatGPT",
        "Claude",
        "DeepSeek",
        "Gemini",
        "Llama",
        "Qwen",
        "Mistral",
        "Cohere",
    ]
    assert [row["label"] for row in slices].count("Other") == 1
    assert arrange_model_counts([]) == []

    make_user(client, "model-bot")
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        from publicpapers.models import Contributor

        person = session.scalar(select(Contributor).where(Contributor.github_login == "model-bot"))
        now = utcnow()
        paper = Paper(
            id=new_id(),
            doi="10.9/models",
            title="Model counts",
            authors=["Ada"],
            year=2020,
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash="sha256:models",
            storage_key="",
            byte_size=1,
            confirmed_at=now,
            created_at=now,
        )
        hidden = Paper(
            id=new_id(),
            doi="10.9/models-cal",
            title="Calibration",
            authors=["Ada"],
            year=2020,
            field="biology",
            source="calibration",
            public=True,
            content_hash="sha256:cal",
            storage_key="",
            byte_size=1,
            created_at=now,
        )
        session.add_all([paper, hidden])
        session.flush()
        visible = Item(
            id=new_id(),
            paper_id=paper.id,
            kind="statistic",
            position=0,
            text="A public check.",
            is_hidden_test=False,
        )
        session.add(visible)
        names = ("GPT-4", "GPT-4", "gpt-4", "Claude", "", "Hidden-Model")
        items = []
        for index, name in enumerate(names):
            host = hidden if name == "Hidden-Model" else paper
            item = Item(
                id=new_id(),
                paper_id=host.id,
                kind="statistic",
                position=index,
                text="A public check.",
                is_hidden_test=name == "Hidden-Model",
            )
            session.add(item)
            items.append(item)
        session.flush()
        for name, item in zip(names, items):
            lease = Lease(
                id=new_id(),
                contributor_id=person.id,
                item_id=item.id,
                created_at=now,
                expires_at=now + timedelta(minutes=30),
                submitted_at=now,
            )
            session.add(lease)
            session.flush()
            session.add(
                Submission(
                    id=new_id(),
                    contributor_id=person.id,
                    item_id=item.id,
                    lease_id=lease.id,
                    model=name,
                    quote="A public check.",
                    extraction={},
                    bot_label="consistent",
                    server_label="consistent",
                    server_evidence={},
                    fingerprint=new_id(),
                    in_confirmed_result=False,
                    created_at=now,
                )
            )
        void_lease = Lease(
            id=new_id(),
            contributor_id=person.id,
            item_id=visible.id,
            created_at=now,
            expires_at=now + timedelta(minutes=30),
            submitted_at=now,
        )
        session.add(void_lease)
        session.flush()
        session.add(
            Submission(
                id=new_id(),
                contributor_id=person.id,
                item_id=visible.id,
                lease_id=void_lease.id,
                model="Voided",
                quote="A public check.",
                extraction={},
                bot_label="consistent",
                server_label="consistent",
                server_evidence={},
                fingerprint=new_id(),
                in_confirmed_result=False,
                created_at=now,
                voided_at=now,
            )
        )
        session.commit()
    finally:
        session.close()
    body = client.get("/api/stats").json()
    assert [row["label"] for row in body["checks_by_model"]] == ["ChatGPT", "Claude", "Unspecified"]
    assert body["checks_by_model"][0]["count"] == 3
    assert body["checks_by_model"][0]["model"] == "chatgpt"
    assert body["checks_by_model"][-1]["count"] == 1
    page = client.get("/")
    assert "Submissions by model" in page.text
    assert "pie-biology" in page.text
    assert page.text.index("ChatGPT") < page.text.index("Unspecified")
    assert "GPT-4" not in page.text
    assert "Hidden-Model" not in page.text
    assert "Voided" not in page.text
    assert "No submissions recorded yet." not in page.text
    assert "Recorded submissions on public studies." in page.text
    assert "fraud" not in page.text.casefold()
    assert "prize" not in page.text.casefold()


def _add_model_submission(session, person, paper, *, model, hidden=False, voided=False, when=None):
    from publicpapers.models import Lease, Submission

    now = when or utcnow()
    item = Item(
        id=new_id(),
        paper_id=paper.id,
        kind="statistic",
        position=0,
        text="A public check.",
        is_hidden_test=hidden,
    )
    session.add(item)
    session.flush()
    lease = Lease(
        id=new_id(),
        contributor_id=person.id,
        item_id=item.id,
        created_at=now,
        expires_at=now + timedelta(minutes=30),
        submitted_at=now,
    )
    session.add(lease)
    session.flush()
    session.add(
        Submission(
            id=new_id(),
            contributor_id=person.id,
            item_id=item.id,
            lease_id=lease.id,
            model=model,
            quote="A public check.",
            extraction={},
            bot_label="consistent",
            server_label="consistent",
            server_evidence={},
            fingerprint=new_id(),
            in_confirmed_result=False,
            created_at=now,
            voided_at=now if voided else None,
        )
    )


def test_checks_by_model_counts_recorded_unconfirmed_submissions(client):
    from sqlalchemy import select

    from publicpapers.models import Contributor

    make_user(client, "open-model-bot")
    session = client.app.state.Session()
    try:
        person = session.scalar(select(Contributor).where(Contributor.github_login == "open-model-bot"))
        now = utcnow()
        open_paper = Paper(
            id=new_id(),
            doi="10.9/open-models",
            title="Open model counts",
            authors=["Ada"],
            year=2020,
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash="sha256:open-models",
            storage_key="",
            byte_size=1,
            created_at=now,
        )
        private = Paper(
            id=new_id(),
            doi="10.9/private-models",
            title="Private model counts",
            authors=["Ada"],
            year=2020,
            field="biology",
            source="pmc_oa",
            public=False,
            content_hash="sha256:private-models",
            storage_key="",
            byte_size=1,
            created_at=now,
        )
        calibration = Paper(
            id=new_id(),
            doi="10.9/cal-models",
            title="Calibration model counts",
            authors=["Ada"],
            year=2020,
            field="biology",
            source="calibration",
            public=True,
            content_hash="sha256:cal-models",
            storage_key="",
            byte_size=1,
            created_at=now,
        )
        session.add_all([open_paper, private, calibration])
        session.flush()
        _add_model_submission(session, person, open_paper, model="Open-Model", when=now)
        _add_model_submission(session, person, open_paper, model="Voided-Open", voided=True, when=now)
        _add_model_submission(session, person, open_paper, model="Hidden-Open", hidden=True, when=now)
        _add_model_submission(session, person, private, model="Private-Model", when=now)
        _add_model_submission(session, person, calibration, model="Cal-Model", when=now)
        session.commit()
        assert open_paper.confirmed_at is None
    finally:
        session.close()

    stats = client.get("/api/stats")
    body = stats.json()
    assert [row["label"] for row in body["checks_by_model"]] == ["Other"]
    assert sum(row["count"] for row in body["checks_by_model"]) == 1
    assert body["checks_by_model"][0]["count"] == 1
    assert body["checks_by_model"][0]["model"] == "other"
    for excluded in ("Open-Model", "Voided-Open", "Hidden-Open", "Private-Model", "Cal-Model"):
        assert excluded not in stats.text
    page = client.get("/")
    assert page.status_code == 200
    assert "Submissions by model" in page.text
    assert "Recorded submissions on public studies." in page.text
    assert "Other" in page.text
    assert "Open-Model" not in page.text
    assert "Voided-Open" not in page.text
    assert "Hidden-Open" not in page.text
    assert "Private-Model" not in page.text
    assert "Cal-Model" not in page.text
    assert "No submissions recorded yet." not in page.text
    assert "fraud" not in page.text.casefold()
    assert "prize" not in page.text.casefold()


def test_checks_by_model_groups_agent_variants_into_families(client):
    from sqlalchemy import select

    from publicpapers.models import Contributor, Submission

    make_user(client, "family-bot")
    session = client.app.state.Session()
    stored = []
    grok_variants = (
        "grok-bot (PublicPapersTester, Ben's test bot)",
        "Grok Bot",
        "grok-3",
        "grok-bot (PublicPapersTester, Ben test bot)",
    )
    family_models = (
        "gpt-4o",
        "chatgpt",
        "o3-mini",
        "claude-3.7-sonnet (Alice's bot)",
        "deepseek-r1",
        "google/gemini-2.0",
        "meta-llama/llama-3",
        "qwen",
        "mistral",
        "custom-agent-handle",
        "another free text model",
    )
    try:
        person = session.scalar(select(Contributor).where(Contributor.github_login == "family-bot"))
        now = utcnow()
        paper = Paper(
            id=new_id(),
            doi="10.9/family-models",
            title="Family model counts",
            authors=["Ada"],
            year=2020,
            field="biology",
            source="pmc_oa",
            public=True,
            content_hash="sha256:family-models",
            storage_key="",
            byte_size=1,
            created_at=now,
        )
        session.add(paper)
        session.flush()
        for name in grok_variants + family_models:
            _add_model_submission(session, person, paper, model=name, when=now)
            stored.append(name)
        session.commit()
        saved = list(session.scalars(select(Submission.model).order_by(Submission.created_at, Submission.id)))
    finally:
        session.close()

    assert sorted(saved) == sorted(stored)
    stats = client.get("/api/stats")
    body = stats.json()
    rows = {row["label"]: row for row in body["checks_by_model"]}
    assert rows["Grok"]["count"] == 4
    assert rows["Grok"]["model"] == "grok"
    assert rows["ChatGPT"]["count"] == 3
    assert rows["Claude"]["count"] == 1
    assert rows["DeepSeek"]["count"] == 1
    assert rows["Gemini"]["count"] == 1
    assert rows["Llama"]["count"] == 1
    assert rows["Qwen"]["count"] == 1
    assert rows["Mistral"]["count"] == 1
    assert rows["Other"]["count"] == 2
    assert [row["label"] for row in body["checks_by_model"]].count("Other") == 1
    leaked = (
        "PublicPapersTester",
        "Ben's test bot",
        "Ben test bot",
        "Alice's bot",
        "custom-agent-handle",
        "another free text model",
        "grok-bot",
        "Grok Bot",
        "gpt-4o",
        "o3-mini",
        "claude-3.7-sonnet",
        "deepseek-r1",
    )
    for text in leaked:
        assert text not in stats.text
    page = client.get("/")
    assert page.status_code == 200
    assert "Submissions by model" in page.text
    assert "Grok" in page.text
    assert "ChatGPT" in page.text
    assert "Claude" in page.text
    assert "Other" in page.text
    for text in leaked:
        assert text not in page.text
    assert "fraud" not in page.text.casefold()
    assert "prize" not in page.text.casefold()


def test_papers_indexed_counts_the_corpus_pool(client):
    from publicpapers.models import CorpusPaper

    session = client.app.state.Session()
    try:
        now = utcnow()
        for index in range(1234):
            session.add(
                CorpusPaper(
                    id=f"pool-{index}",
                    doi=f"10.9/pool-{index}",
                    title="Indexed",
                    source_url=f"https://doi.org/10.9/pool-{index}",
                    created_at=now,
                    updated_at=now,
                )
            )
        session.commit()
    finally:
        session.close()
    body = client.get("/api/stats").json()
    assert body["papers_indexed"] == 1234
    page = client.get("/")
    assert "Studies indexed" in page.text
    assert "1,234" in page.text
    assert "Studies indexed. Records currently in the index." in page.text


def _stats_paper(session, *, doi, title, source="pmc_oa", public=True, confirmed=False):
    now = utcnow()
    paper = Paper(
        id=new_id(),
        doi=doi,
        title=title,
        authors=["Ada"],
        year=2020,
        field="biology",
        source=source,
        public=public,
        content_hash=f"sha256:{doi}",
        storage_key="",
        byte_size=1,
        confirmed_at=now if confirmed else None,
        created_at=now,
    )
    session.add(paper)
    session.flush()
    return paper


def _stats_item(session, paper, *, label=None, hidden=False, confirmed=False, text="A public check."):
    now = utcnow()
    item = Item(
        id=new_id(),
        paper_id=paper.id,
        kind="statistic",
        position=0,
        text=text,
        is_hidden_test=hidden,
        confirmed_label=label,
        confirmed_at=now if confirmed or label else None,
    )
    session.add(item)
    session.flush()
    return item


def test_items_confirmed_is_an_aggregate_public_count(client):
    session = client.app.state.Session()
    try:
        open_public = _stats_paper(
            session,
            doi="10.9/open-consensus",
            title="OPEN-CONSENSUS secret title",
        )
        _stats_item(session, open_public, label="consistent", text="OPEN-CONSENSUS secret quote")
        _stats_item(session, open_public, label="inconsistent")
        _stats_item(session, open_public, label=None)

        confirmed_public = _stats_paper(
            session,
            doi="10.9/done-consensus",
            title="Done consensus study",
            confirmed=True,
        )
        _stats_item(session, confirmed_public, label="consistent")

        hidden_host = _stats_paper(
            session,
            doi="10.9/hidden-consensus",
            title="HIDDEN-CONSENSUS secret title",
        )
        _stats_item(session, hidden_host, label="consistent", hidden=True, text="HIDDEN-CONSENSUS secret quote")

        calibration = _stats_paper(
            session,
            doi="10.9/cal-consensus",
            title="CAL-CONSENSUS secret title",
            source="calibration",
        )
        _stats_item(session, calibration, label="consistent", text="CAL-CONSENSUS secret quote")

        private = _stats_paper(
            session,
            doi="10.9/private-consensus",
            title="PRIVATE-CONSENSUS secret title",
            public=False,
        )
        _stats_item(session, private, label="consistent", text="PRIVATE-CONSENSUS secret quote")

        unlabeled = _stats_paper(
            session,
            doi="10.9/unlabeled-consensus",
            title="Unlabeled consensus study",
        )
        _stats_item(session, unlabeled, label="", confirmed=True)
        missing_label = _stats_item(session, unlabeled, label=None)
        missing_label.confirmed_at = utcnow()
        session.commit()
    finally:
        session.close()

    stats = client.get("/api/stats")
    assert stats.status_code == 200
    body = stats.json()
    assert body["items_confirmed"] == 3
    assert isinstance(body["items_confirmed"], int)
    assert "items_confirmed_consistent" not in body
    assert "items_confirmed_inconsistent" not in body
    assert "items_confirmed_not_applicable" not in body
    dumped = stats.text
    for secret in (
        "OPEN-CONSENSUS secret title",
        "OPEN-CONSENSUS secret quote",
        "HIDDEN-CONSENSUS secret title",
        "HIDDEN-CONSENSUS secret quote",
        "CAL-CONSENSUS secret title",
        "CAL-CONSENSUS secret quote",
        "PRIVATE-CONSENSUS secret title",
        "PRIVATE-CONSENSUS secret quote",
        "10.9/open-consensus",
        "10.9/hidden-consensus",
        "10.9/cal-consensus",
        "10.9/private-consensus",
    ):
        assert secret not in dumped
    page = client.get("/")
    assert page.status_code == 200
    assert "Items confirmed" in page.text
    assert ">3</strong>" in page.text
    for secret in (
        "OPEN-CONSENSUS secret title",
        "OPEN-CONSENSUS secret quote",
        "HIDDEN-CONSENSUS secret title",
        "CAL-CONSENSUS secret title",
        "PRIVATE-CONSENSUS secret title",
    ):
        assert secret not in page.text
    assert "fraud" not in page.text.casefold()
    assert "prize" not in page.text.casefold()
    css = client.get("/static/style.css").text
    assert ".stat-grid li:nth-child(10)" in css
    assert "flex-wrap: wrap" in css
