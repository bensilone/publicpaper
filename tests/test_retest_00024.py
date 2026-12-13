"""Released leases cannot be submitted, and clinical papers leave physics and math."""

from datetime import timedelta

from publicpapers.fields import field_from_openalex, field_from_text, reclassify_field
from publicpapers.jobs.papers import reclassify_stored
from publicpapers.models import Lease, Paper, Submission
from publicpapers.service import new_id, utcnow, void_submissions_on_released_leases
from tests.test_api import MEAN_OK, add_paper, auth, make_user


def test_clinical_and_imaging_papers_are_not_physics_or_math():
    assert field_from_text("PET/CT patients") == "medicine"
    assert field_from_text("TMTV") == "medicine"
    assert field_from_text("DECT/PCD-CT") == "medicine"
    assert field_from_text("liver SUV") == "medicine"
    assert field_from_text("leptospirosis") == "medicine"
    assert field_from_text("Physical Review Letters superconductivity") == "physics"
    assert field_from_openalex(
        {"topics": [{"display_name": "PET/CT", "field": {"display_name": "Physics and Astronomy"}}]}
    ) == "medicine"
    assert field_from_openalex(
        {"topics": [{"display_name": "leptospirosis", "field": {"display_name": "Mathematics"}}]}
    ) == "medicine"
    assert field_from_openalex(
        {"topics": [{"display_name": "Stars", "field": {"display_name": "Physics and Astronomy"}}]}
    ) == "physics"
    assert reclassify_field("physics", title="PET/CT patients") == "medicine"
    assert reclassify_field("math", title="leptospirosis") == "medicine"
    assert reclassify_field("medicine", title="PET/CT patients") == "medicine"
    assert reclassify_field("physics", title="Physical Review Letters superconductivity") == "physics"


def test_reclassify_of_a_clinical_title_is_idempotent(client):
    session = client.app.state.Session()
    try:
        paper = Paper(
            id=new_id(),
            doi="10.9/petct",
            title="PET/CT patients",
            authors=[],
            year=2020,
            field="physics",
            source="pmc_oa",
            public=True,
            content_hash="sha256:pet",
            storage_key="",
            byte_size=1,
            created_at=utcnow(),
        )
        session.add(paper)
        session.commit()
        assert reclassify_stored(session) == 1
        session.commit()
        session.expire_all()
        assert session.get(Paper, paper.id).field == "medicine"
        assert reclassify_stored(session) == 0
    finally:
        session.close()


def test_a_released_lease_cannot_be_submitted(client):
    add_paper(client, doi="10.9/physlease", field="physics", texts=[("statistic", MEAN_OK)])
    add_paper(client, doi="10.9/chemlease", field="chemistry", texts=[("statistic", MEAN_OK)])
    make_user(client, "rel24")
    headers = auth("rel24")
    client.put(
        "/api/me/preferences",
        headers=headers,
        json={"fields": ["physics"], "recency": "any", "kinds": ["statistic"]},
    )
    assigned = client.post("/api/assignments", headers=headers, json={})
    assert assigned.status_code == 200, assigned.text
    lease_id = assigned.json()["lease_id"]
    switched = client.put("/api/me/preferences", headers=headers, json={"fields": ["chemistry"]})
    assert switched.status_code == 200, switched.text
    again = client.post(
        f"/api/assignments/{lease_id}/release",
        headers=headers,
        json={},
    )
    assert again.status_code == 409
    assert again.json()["error"] == "lease_already_released"
    posted = client.post(
        "/api/submissions",
        headers=headers,
        json={
            "lease_id": lease_id,
            "model": "test-model",
            "quote": "mean score of 5.20 (N = 10)",
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )
    assert posted.status_code == 409, posted.text
    assert posted.json()["error"] == "lease_already_released"
    session = client.app.state.Session()
    try:
        assert session.query(Submission).count() == 0
    finally:
        session.close()


def test_manual_release_and_expiry_also_block_submit(client):
    add_paper(client, doi="10.9/manual", field="biology", texts=[("statistic", MEAN_OK)])
    make_user(client, "manual24")
    headers = auth("manual24")
    client.put("/api/me/preferences", headers=headers, json={"fields": ["biology"], "recency": "any"})
    assigned = client.post("/api/assignments", headers=headers, json={})
    assert assigned.status_code == 200, assigned.text
    lease_id = assigned.json()["lease_id"]
    released = client.post(f"/api/assignments/{lease_id}/release", headers=headers, json={"reason": "skip"})
    assert released.status_code == 200, released.text
    posted = client.post(
        "/api/submissions",
        headers=headers,
        json={
            "lease_id": lease_id,
            "model": "test-model",
            "quote": "mean score of 5.20 (N = 10)",
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )
    assert posted.status_code == 409
    assert posted.json()["error"] == "lease_already_released"
    session = client.app.state.Session()
    try:
        lease = session.get(Lease, lease_id)
        lease.released_at = None
        lease.expires_at = utcnow() - timedelta(minutes=1)
        session.commit()
    finally:
        session.close()
    expired = client.post(
        "/api/submissions",
        headers=headers,
        json={
            "lease_id": lease_id,
            "model": "test-model",
            "quote": "mean score of 5.20 (N = 10)",
            "extraction": {"check": "grim", "mean": "5.20", "n": 10},
            "label": "consistent",
        },
    )
    assert expired.status_code == 409
    assert expired.json()["error"] == "lease_expired"


def test_boot_voids_a_submission_made_on_a_released_lease(client):
    item_id = add_paper(client, doi="10.9/voidrel", field="biology", texts=[("statistic", MEAN_OK)])[0]
    other_id = add_paper(client, doi="10.9/voidkeep", field="biology", texts=[("statistic", MEAN_OK)])[0]
    make_user(client, "voidrel")
    session = client.app.state.Session()
    try:
        from sqlalchemy import select

        from publicpapers.models import Contributor

        contributor = session.scalar(select(Contributor).where(Contributor.github_login == "voidrel"))
        released = utcnow() - timedelta(minutes=5)
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            created_at=released - timedelta(minutes=1),
            expires_at=utcnow() + timedelta(minutes=20),
            released_at=released,
            release_reason="preferences",
        )
        session.add(lease)
        session.flush()
        bad = Submission(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            lease_id=lease.id,
            model="old",
            quote="mean score of 5.20 (N = 10)",
            extraction={"check": "grim", "mean": "5.20", "n": 10},
            bot_label="consistent",
            server_label="consistent",
            server_evidence={"check": "grim"},
            fingerprint="old",
            created_at=released + timedelta(seconds=30),
        )
        kept_lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=other_id,
            created_at=utcnow() - timedelta(minutes=10),
            expires_at=utcnow() + timedelta(minutes=10),
            submitted_at=utcnow() - timedelta(minutes=9),
            released_at=utcnow(),
            release_reason="reopened",
        )
        session.add(kept_lease)
        session.flush()
        kept = Submission(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=other_id,
            lease_id=kept_lease.id,
            model="old",
            quote="mean score of 5.20 (N = 10)",
            extraction={"check": "grim", "mean": "5.20", "n": 10},
            bot_label="consistent",
            server_label="consistent",
            server_evidence={"check": "grim"},
            fingerprint="kept",
            created_at=utcnow() - timedelta(minutes=9),
        )
        session.add_all([bad, kept])
        session.commit()
        voided = void_submissions_on_released_leases(session, client.app.state.storage, client.app.state.settings)
        session.commit()
        assert voided == 1
        session.expire_all()
        stored = session.get(Submission, bad.id)
        assert stored.voided_at is not None
        assert stored.void_reason == "submitted on released lease"
        assert session.get(Submission, kept.id).voided_at is None
        assert void_submissions_on_released_leases(session, client.app.state.storage, client.app.state.settings) == 0
    finally:
        session.close()
