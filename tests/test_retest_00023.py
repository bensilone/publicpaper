"""Preferences, field labels, significance markers, and label amendments."""

from sqlalchemy import select

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.runner import run_check
from publicpapers.fields import field_from_openalex, field_from_text, reclassify_field
from publicpapers.jobs.papers import reclassify_stored
from publicpapers.models import CorpusPaper, Paper, Submission
from publicpapers.service import new_id, utcnow
from tests.test_api import add_paper, auth, make_user

NEURO = {
    "topics": [
        {
            "display_name": "Visual cortex",
            "field": {"display_name": "Neuroscience"},
            "domain": {"display_name": "Life Sciences"},
        },
        {
            "display_name": "Mathematical model",
            "field": {"display_name": "Mathematics"},
            "domain": {"display_name": "Physical Sciences"},
        },
    ]
}


def test_field_words_do_not_treat_physical_or_mathematical_as_disciplines():
    assert field_from_text("Bone mass and physical activity in adults") is None
    assert field_from_text("Height and physical growth of children") is None
    assert field_from_text("Eye-tracking during reading") is None
    assert field_from_text("A mathematical model of neuroscience circuits") == "biology"
    assert field_from_text("Physical Review Letters superconductivity") is None
    assert field_from_openalex(NEURO) == "biology"
    assert (
        field_from_openalex(
            {
                "topics": [
                    {
                        "display_name": "Alloy",
                        "field": {"display_name": "Materials Science"},
                        "domain": {"display_name": "Physical Sciences"},
                    }
                ]
            }
        )
        == "chemistry"
    )
    assert field_from_openalex(
        {"topics": [{"display_name": "Stars", "field": {"display_name": "Physics and Astronomy"}}]}
    ) == "physics"
    assert reclassify_field("physics", title="Bone mass and physical activity") == "other"
    assert reclassify_field("math", subject="Neuroscience", title="A mathematical model") == "biology"
    assert reclassify_field("biology", title="Bone mass and physical activity") == "biology"
    assert reclassify_field("other", title="Bone mass and physical activity") == "other"


def test_reclassify_is_idempotent(client):
    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/reclass",
            title="A mathematical model of neuroscience",
            authors=[],
            year=2020,
            field="math",
            source="pmc_oa",
            public=True,
            content_hash="sha256:reclass",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(paper)
        session.flush()
        session.add(
            CorpusPaper(
                id=new_id(),
                doi="10.9/reclass",
                title=paper.title,
                journal="Journal of Neuroscience",
                year=2020,
                field="math",
                subject="Neuroscience",
                source="europepmc",
                source_url="https://example.test/reclass",
                paper_id=paper.id,
                sample_key=1,
                created_at=utcnow(),
                updated_at=utcnow(),
            )
        )
        session.commit()
        assert reclassify_stored(session) == 1
        session.commit()
        session.expire_all()
        stored = session.scalar(select(Paper).where(Paper.doi == "10.9/reclass"))
        assert stored.field == "biology"
        assert reclassify_stored(session) == 0
    finally:
        session.close()


def test_preferences_are_readable_and_validated(client):
    make_user(client, "prefs23")
    headers = auth("prefs23")
    missing = client.get("/api/me/preferences", headers=headers)
    assert missing.status_code == 200, missing.text
    stored = client.put(
        "/api/me/preferences",
        headers=headers,
        json={"fields": ["Biology"], "recency": "Newer", "kinds": ["Statistic"]},
    )
    assert stored.status_code == 200, stored.text
    assert stored.json()["fields"] == ["biology"]
    assert stored.json()["recency"] == "newer"
    assert stored.json()["kinds"] == ["statistic"]
    assert "biology" in stored.json()["available_fields"] or stored.json()["available_fields"] == []
    again = client.get("/api/me/preferences", headers=headers)
    assert again.json()["fields"] == stored.json()["fields"]
    assert again.json()["recency"] == stored.json()["recency"]
    assert again.json()["kinds"] == stored.json()["kinds"]
    assert again.json()["available_fields"] == stored.json()["available_fields"]
    empty = client.put("/api/me/preferences", headers=headers, json={})
    assert empty.status_code == 200, empty.text
    assert empty.json()["fields"] == ["biology"]
    extra = client.put("/api/me/preferences", headers=headers, json={"foo": 1})
    assert extra.status_code == 422
    for key, code in (("fields", "bad_field"), ("recency", "bad_recency"), ("kinds", "bad_kind")):
        null = client.put("/api/me/preferences", headers=headers, json={key: None})
        assert null.status_code == 422, null.text
        assert null.json()["error"] == code
        assert "null" in null.json()["message"]
    every = client.put("/api/me/preferences", headers=headers, json={"fields": [], "kinds": []})
    assert every.status_code == 200, every.text
    assert every.json()["fields"] == []
    assert every.json()["kinds"] == ["statistic", "table", "reference", "code_consistency", "metadata_check"]
    mixed = client.put("/api/me/preferences", headers=headers, json={"fields": ["biology", "any"]})
    assert mixed.status_code == 422
    assert mixed.json()["error"] == "bad_field"
    none = client.post("/api/assignments", headers=headers, json={})
    # No papers in this test, so the empty field list still has nothing to assign
    # unless calibration items are served. The message tells the bot what to do.
    if none.status_code == 404:
        assert none.json()["error"] == "no_items"
        assert "Broaden" in none.json()["message"]


def test_a_preference_change_releases_a_lease_that_no_longer_matches(client):
    add_paper(client, doi="10.9/phys", field="physics", texts=[("statistic", "The mean was 5.20 (N = 10).")])
    add_paper(client, doi="10.9/bio", field="biology", texts=[("table", "Table 1. The mean was 4.00 (N = 8).")])
    make_user(client, "switch23")
    headers = auth("switch23")
    client.put(
        "/api/me/preferences",
        headers=headers,
        json={"fields": ["physics"], "recency": "any", "kinds": ["statistic"]},
    )
    first = client.post("/api/assignments", headers=headers, json={})
    assert first.status_code == 200, first.text
    assert first.json()["item"]["field"] == "physics"
    switched = client.put("/api/me/preferences", headers=headers, json={"fields": ["biology"], "kinds": ["table"]})
    assert switched.status_code == 200, switched.text
    second = client.post("/api/assignments", headers=headers, json={})
    assert second.status_code == 200, second.text
    assert second.json()["lease_id"] != first.json()["lease_id"]
    assert second.json()["item"]["field"] == "biology"
    assert second.json()["item"]["kind"] == "table"


def test_sig_stars_accepts_a_printed_p_and_needs_a_legend():
    legend = {"*": "0.05", "**": "0.01"}
    ok, evidence = run_check(
        normalize_extraction(
            {"check": "sig_stars", "location": "Table 6", "stars": "*", "legend": legend, "p": "0.03"},
            "table",
        )
    )
    assert ok == "consistent"
    assert evidence["p_interval"][1] < 0.05
    bad, _bad = run_check(
        normalize_extraction(
            {"check": "sig_stars", "location": "Table 6", "stars": "**", "legend": legend, "p": "0.03"},
            "table",
        )
    )
    assert bad == "inconsistent"
    bare, bare_evidence = run_check(
        normalize_extraction(
            {"check": "sig_stars", "location": "Table 6", "stars": "*", "p": "0.03"},
            "table",
        )
    )
    assert bare == "not_applicable"
    assert bare_evidence["reason"] == "no_legend"


def test_a_contributor_can_amend_a_label_without_changing_the_server_outcome(client):
    text = "The treated group had a mean score of 5.23 (N = 10) on the integer scale."
    item_id = add_paper(client, doi="10.9/amend", field="biology", texts=[("statistic", text)])[0]
    make_user(client, "amend23")
    make_user(client, "other23")
    headers = auth("amend23")
    client.put("/api/me/preferences", headers=headers, json={"fields": ["biology"], "recency": "any", "kinds": []})
    assigned = client.post("/api/assignments", headers=headers, json={})
    assert assigned.status_code == 200, assigned.text
    posted = client.post(
        "/api/submissions",
        headers=headers,
        json={
            "lease_id": assigned.json()["lease_id"],
            "model": "test-model",
            "quote": "mean score of 5.23 (N = 10)",
            "extraction": {"check": "grim", "mean": "5.23", "n": 10},
            "label": "consistent",
        },
    )
    assert posted.status_code == 200, posted.text
    submission_id = posted.json()["submission_id"]
    server = posted.json()["outcome"]
    amended = client.post(
        f"/api/submissions/{submission_id}/label",
        headers=headers,
        json={"label": "inconsistent"},
    )
    assert amended.status_code == 200, amended.text
    body = amended.json()
    assert body["submitted_label"] == "consistent"
    assert body["outcome"] == server
    assert body["label_amendments"][-1]["label"] == "inconsistent"
    assert body["label_amendments"][-1]["source"] == "contributor"
    assert "at" in body["label_amendments"][-1]
    same = client.post(
        f"/api/submissions/{submission_id}/label",
        headers=headers,
        json={"label": "inconsistent"},
    )
    assert same.status_code == 409
    foreign = client.post(
        f"/api/submissions/{submission_id}/label",
        headers=auth("other23"),
        json={"label": "not_applicable"},
    )
    assert foreign.status_code == 404
    session = client.app.state.Session()
    try:
        stored = session.get(Submission, submission_id)
        assert stored.bot_label == "consistent"
        assert stored.server_label == server
        assert len(stored.label_amendments) == 1
    finally:
        session.close()
