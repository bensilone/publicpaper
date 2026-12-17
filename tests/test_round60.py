"""Host redirect, stable fields, comma decimals, and author order."""

from datetime import timedelta

from publicpapers.checks.references import authors_match
from publicpapers.fields import field_from_openalex
from publicpapers.jobs.papers import _primary_destination
from publicpapers.labels import CONSISTENT, REFERENCE_METADATA_MISMATCH
from publicpapers.models import Lease, Submission
from publicpapers.service import new_id, repair_author_order_labels, utcnow
from tests.test_api import add_paper, make_user
from tests.test_reclassify_quality import _propose, _row, _topic


def test_run_app_redirects_to_the_apex_and_health_stays(client):
    home = client.get("/", headers={"host": "publicpapers-606421678425.us-east1.run.app"}, follow_redirects=False)
    assert home.status_code == 308
    assert home.headers["location"] == "https://publicpaper.org/"
    queried = client.get(
        "/lookup",
        params={"doi": "10.1000/example"},
        headers={"host": "service-abc.run.app"},
        follow_redirects=False,
    )
    assert queried.status_code == 308
    assert queried.headers["location"] == "https://publicpaper.org/lookup?doi=10.1000%2Fexample"
    posted = client.post(
        "/api/assignments",
        headers={"host": "publicpapers-606421678425.us-east1.run.app"},
        follow_redirects=False,
    )
    assert posted.status_code == 308
    health = client.get("/health", headers={"host": "publicpapers-606421678425.us-east1.run.app"})
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    www = client.get("/how-it-works", headers={"host": "www.publicpaper.org"}, follow_redirects=False)
    assert www.status_code == 301
    assert www.headers["location"] == "https://publicpaper.org/how-it-works"
    apex = client.get("/", headers={"host": "publicpaper.org"}, follow_redirects=False)
    assert apex.status_code == 200


def test_classifier_is_stable_when_repeated_or_reordered():
    primary = _topic(
        "Physical Sciences",
        "Physics and Astronomy",
        "Atomic and Molecular Physics, and Optics",
        "Quantum Computing Algorithms and Architecture",
        score=0.9,
        field_id="https://openalex.org/fields/31",
    )
    second = _topic(
        "Physical Sciences",
        "Physics and Astronomy",
        "Atomic and Molecular Physics, and Optics",
        "Quantum optics",
        score=0.3,
        field_id="https://openalex.org/fields/31",
    )
    title = "A quantum computing algorithm under noise"
    forward = {"primary_topic": primary, "topics": [second, primary]}
    backward = {"primary_topic": primary, "topics": [primary, second]}
    first = field_from_openalex(forward, title=title, current="physics")
    again = field_from_openalex(forward, title=title, current=first)
    other_order = field_from_openalex(backward, title=title, current=first)
    assert first == again == other_order == "computer_science"


def test_tester_fields_land_where_the_topic_and_title_say():
    """The eight that were still wrong, then the eight that already land."""
    moves = [
        (
            "22",
            "engineering",
            "Virtual commissioning of the Korea Light Source Hard X-ray Nanoprobe beamline "
            "with multilingual natural language control",
            "computer_science",
        ),
        (
            "22",
            "engineering",
            "Physics-Informed Simulation and Time-Series Classification of Ground-Based Infrared Radiance",
            "computer_science",
        ),
        (
            "22",
            "engineering",
            "Effects of muscle strength training combined with neuromuscular electrical stimulation on pain",
            "medicine",
        ),
        (
            "19",
            "math",
            "Station-specific thunderstorm forecasting using climate predictors",
            "other",
        ),
        (
            "26",
            "math",
            "Evaluating bias in target trial emulation for heart failure",
            "medicine",
        ),
        (
            "26",
            "math",
            "Beyond death counts: how COVID-19 affected excess mortality",
            "medicine",
        ),
        (
            "31",
            "physics",
            "Symmetry-constrained hybrid quantum-classical convolutional neural networks "
            "for rotation-robust face recognition",
            "computer_science",
        ),
        (
            "31",
            "physics",
            "Training-Free Quantum Architecture Search Under Realistic Noise",
            "computer_science",
        ),
    ]
    for field_id, stored, title, expected in moves:
        row = _row(title=title, field=stored, topic_field_id=field_id)
        assert _primary_destination(row, None, title, stored) == expected, title
    # Quantum optics stays physics. A second pass does not move the corrected row.
    optics = _row(title="Quantum optics of a trapped ion", field="physics", topic_field_id="31")
    assert _primary_destination(optics, None, optics.title, "physics") is None
    settled = _row(
        title=moves[0][2],
        field="computer_science",
        topic_field_id="22",
    )
    assert _primary_destination(settled, None, settled.title, "computer_science") is None

    rfid = _topic(
        "Physical Sciences",
        "Computer Science",
        "Computer Networks and Communications",
        "Computer Networks",
        field_id="https://openalex.org/fields/17",
    )
    assert _propose("RFID tag antennas for a wireless network", rfid, "computer_science") == "engineering"
    art = _topic(
        "Life Sciences",
        "Neuroscience",
        "Cognitive Neuroscience",
        "Cognitive Neuroscience",
        field_id="https://openalex.org/fields/28",
    )
    assert (
        _propose("Judging AI-generated paintings: art-education differences", art, "biology")
        == "psychology"
    )
    prose = _topic(
        "Social Sciences",
        "Arts and Humanities",
        "Literature and Literary Theory",
        "Literature",
        field_id="https://openalex.org/fields/12",
    )
    assert (
        _propose("Hierarchical effects of stream-of-consciousness on real-time empathy", prose, "social_science")
        == "psychology"
    )
    gas = _topic(
        "Physical Sciences",
        "Mathematics",
        "Applied Mathematics",
        "Applied Mathematics",
        field_id="https://openalex.org/fields/26",
    )
    assert _propose("Raman Thermometry of Confined Gas Milli-Flows", gas, "math") == "physics"
    lamp = _topic(
        "Social Sciences",
        "Social Sciences",
        "Human Factors and Ergonomics",
        "Human Factors and Ergonomics",
        field_id="https://openalex.org/fields/33",
    )
    assert _propose("An Embedded Smart Desk Lamp with Dynamic Following", lamp, "medicine") == "engineering"


def test_author_order_only_repairs_the_stored_label(client):
    make_user(client, "order-bot")
    item_ids = add_paper(
        client,
        doi="10.9/author-order",
        field="biology",
        texts=[
            ("reference", "Smith A, Lee B. A paper. 2019."),
            ("reference", "Wong A. Another paper. 2019."),
        ],
    )
    item_id, other_id = item_ids
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor
        from sqlalchemy import select

        person = session.scalar(select(Contributor).where(Contributor.github_login == "order-bot"))
        now = utcnow()
        lease = Lease(
            id=new_id(),
            contributor_id=person.id,
            item_id=item_id,
            created_at=now,
            expires_at=now + timedelta(minutes=30),
            submitted_at=now,
        )
        other_lease = Lease(
            id=new_id(),
            contributor_id=person.id,
            item_id=other_id,
            created_at=now,
            expires_at=now + timedelta(minutes=30),
            submitted_at=now,
        )
        session.add_all([lease, other_lease])
        session.flush()
        order_only = Submission(
            id="006b1e73-order",
            contributor_id=person.id,
            item_id=item_id,
            lease_id=lease.id,
            model="test",
            quote="Smith A, Lee B. A paper. 2019.",
            extraction={
                "check": "reference",
                "title": "A paper",
                "authors": ["Lee, B", "Smith, A"],
                "year": 2019,
            },
            bot_label="consistent",
            server_label=REFERENCE_METADATA_MISMATCH,
            server_evidence={
                "title_matches": True,
                "year_matches": True,
                "doi_matches": True,
                "authors_match": False,
                "record_authors": ["A Smith", "B Lee"],
            },
            fingerprint="order-only",
            in_confirmed_result=False,
            created_at=now,
        )
        real_mismatch = Submission(
            id=new_id(),
            contributor_id=person.id,
            item_id=other_id,
            lease_id=other_lease.id,
            model="test",
            quote="Other authors.",
            extraction={
                "check": "reference",
                "title": "A paper",
                "authors": ["Wong, Ann"],
                "year": 2019,
            },
            bot_label="consistent",
            server_label=REFERENCE_METADATA_MISMATCH,
            server_evidence={
                "title_matches": True,
                "year_matches": True,
                "doi_matches": True,
                "authors_match": False,
                "record_authors": ["A Smith", "B Lee"],
            },
            fingerprint="real-mismatch",
            in_confirmed_result=False,
            created_at=now,
        )
        session.add_all([order_only, real_mismatch])
        session.commit()
        assert authors_match(["Lee, B", "Smith, A"], ["A Smith", "B Lee"], et_al=False)[0] is True
        assert repair_author_order_labels(session) == 1
        session.commit()
        stored = session.get(Submission, "006b1e73-order")
        assert stored.server_label == CONSISTENT
        assert stored.server_evidence["authors_jaccard"] == 1.0
        assert stored.server_evidence["authors_printed_matched"] == "2/2"
        assert session.get(Submission, real_mismatch.id).server_label == REFERENCE_METADATA_MISMATCH
        assert repair_author_order_labels(session) == 0
    finally:
        session.close()


def test_consistent_et_al_refreshes_a_misleading_jaccard(client):
    """006b1e73 is already consistent and still stored authors_jaccard 0.2."""
    make_user(client, "jaccard-bot")
    item_ids = add_paper(
        client,
        doi="10.9/et-al-jaccard",
        field="biology",
        texts=[("reference", "Lovelace A, et al. A paper. 2014.")],
    )
    session = client.app.state.Session()
    try:
        from publicpapers.models import Contributor
        from sqlalchemy import select

        person = session.scalar(select(Contributor).where(Contributor.github_login == "jaccard-bot"))
        now = utcnow()
        lease = Lease(
            id=new_id(),
            contributor_id=person.id,
            item_id=item_ids[0],
            created_at=now,
            expires_at=now + timedelta(minutes=30),
            submitted_at=now,
        )
        session.add(lease)
        session.flush()
        row = Submission(
            id="006b1e73",
            contributor_id=person.id,
            item_id=item_ids[0],
            lease_id=lease.id,
            model="test",
            quote="Lovelace A, et al. A paper. 2014.",
            extraction={
                "check": "reference",
                "title": "A paper",
                "authors": ["Lovelace, A."],
                "year": 2014,
            },
            bot_label="consistent",
            server_label=CONSISTENT,
            server_evidence={
                "title_matches": True,
                "year_matches": True,
                "doi_matches": True,
                "authors_match": True,
                "authors_jaccard": 0.2,
                "record_authors": [
                    "Ada Lovelace",
                    "Alan Roe",
                    "Mina Cho",
                    "Grace Hopper",
                    "Joan Smith",
                ],
            },
            fingerprint="et-al-jaccard",
            in_confirmed_result=False,
            created_at=now,
        )
        session.add(row)
        session.commit()
        assert repair_author_order_labels(session) == 1
        session.commit()
        stored = session.get(Submission, "006b1e73")
        assert stored.server_label == CONSISTENT
        assert stored.server_evidence["authors_jaccard"] == 1.0
        assert stored.server_evidence["authors_printed_matched"] == "1/1"
        assert repair_author_order_labels(session) == 0
    finally:
        session.close()
