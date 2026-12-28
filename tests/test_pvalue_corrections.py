"""Corrected p-values stay an uncorrected server check, with reviewer guidance."""

from datetime import timedelta
from pathlib import Path

from sqlalchemy import select

from publicpapers.benign import BENIGN_KEYS, BENIGN_TEXT, BEFORE_INCONSISTENT, checklist
from publicpapers.checks.pvalues import pvalue_result
from publicpapers.checks.special import f_survival, student_t_two_tailed
from publicpapers.jointext import render_join_text
from publicpapers.labels import P_VALUE_MISMATCH, SIGNIFICANCE_THRESHOLD_MISMATCH
from publicpapers.models import Contributor, Item, Lease, Paper, Submission
from publicpapers.pvalue_reopen import (
    confirmed_pvalue_flags,
    normalize_pmcid,
    reopen_confirmed_pvalue_flags,
)
from publicpapers.service import REOPEN_VOID_REASON, ApiError, new_id, utcnow
from tests.test_api import add_paper, auth, make_user


HOLM_QUOTE = "t(53) = 2.36, p = 0.066"
GG_QUOTE = "F(2, 38) = 0.02, p = 0.930"


def test_the_new_benign_key_is_on_the_checklist():
    keys = [row["key"] for row in checklist()]
    assert keys == [
        "rounding_or_truncation",
        "pdf_or_ocr_extraction",
        "unit_or_scale_conversion",
        "subgroup_or_denominator_definition",
        "covariate_or_model_adjustment",
        "multiplicity_or_sphericity_correction",
        "publisher_correction_or_notice",
    ]
    assert "multiplicity_or_sphericity_correction" in BENIGN_KEYS
    text = BENIGN_TEXT["multiplicity_or_sphericity_correction"]
    assert "Holm" in text
    assert "Greenhouse-Geisser" in text
    assert "Huynh-Feldt" in text
    assert "multiple-comparison or sphericity correction" in BEFORE_INCONSISTENT


def test_the_new_benign_key_is_accepted_on_a_submission(client):
    item_id = add_paper(
        client,
        doi="10.9/corrected-p",
        field="biology",
        texts=[("statistic", HOLM_QUOTE)],
    )[0]
    make_user(client, "corr-bot")
    client.put(
        "/api/me/preferences",
        headers=auth("corr-bot"),
        json={"fields": ["biology"], "recency": "any"},
    )
    assigned = client.post("/api/assignments", headers=auth("corr-bot"), json={})
    assert assigned.status_code == 200, assigned.text
    keys = [row["key"] for row in assigned.json()["benign_explanations"]["checklist"]]
    assert "multiplicity_or_sphericity_correction" in keys
    posted = client.post(
        "/api/submissions",
        headers=auth("corr-bot"),
        json={
            "lease_id": assigned.json()["lease_id"],
            "model": "test-model",
            "quote": HOLM_QUOTE,
            "extraction": {
                "check": "not_applicable",
                "reason": "Holm-adjusted post-hoc p-value.",
            },
            "label": "not_applicable",
            "benign_explanations_checked": ["multiplicity_or_sphericity_correction"],
            "disproval_note": "Methods say post-hoc p-values are Holm-adjusted.",
        },
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["benign_explanations_checked"] == [
        "multiplicity_or_sphericity_correction"
    ]
    assert posted.json()["outcome"] == "not_applicable"
    assert item_id == assigned.json()["item"]["id"]


def test_join_text_tells_reviewers_how_to_treat_corrected_p_values():
    text = render_join_text("http://localhost:8000")
    stored = Path("join.txt").read_text(encoding="utf-8")
    assert stored == text
    assert "multiplicity_or_sphericity_correction" in text
    assert "Holm" in text
    assert "Bonferroni" in text
    assert "Tukey" in text
    assert "FDR" in text
    assert "Greenhouse-Geisser" in text
    assert "Huynh-Feldt" in text
    assert "whole-number, uncorrected" in text
    assert "F(2, 38) = 0.02 prints" in text
    assert "0.930" in text
    assert "0.980" in text
    assert "smaller than the uncorrected p" in text
    assert "not enough" in text
    assert "step-down" in text
    assert "cannot rule it out" in text
    assert "ruled out for this test" in text
    assert "correlations" in text
    how = Path("publicpapers/site/templates/how.html").read_text(encoding="utf-8")
    assert "Holm" not in how
    assert "Greenhouse" not in how


def test_uncorrected_holm_example_from_pmc13772524_still_mismatches():
    uncorrected = student_t_two_tailed(2.36, 53)
    assert abs(uncorrected - 0.0220) < 0.0005
    assert abs(uncorrected * 3 - 0.066) < 0.0005
    label, evidence = pvalue_result(
        {
            "check": "pvalue",
            "test": "t",
            "statistic": "2.36",
            "df": 53,
            "p": "0.066",
            "comparison": "=",
            "tails": 2,
        }
    )
    assert label == SIGNIFICANCE_THRESHOLD_MISMATCH
    assert evidence["p_recomputed"] == uncorrected


def test_holm_second_example_from_pmc13772524_still_mismatches():
    uncorrected = student_t_two_tailed(2.46, 120)
    assert abs(uncorrected * 3 - 0.046) < 0.0005
    label, evidence = pvalue_result(
        {
            "check": "pvalue",
            "test": "t",
            "statistic": "2.46",
            "df": 120,
            "p": "0.046",
            "comparison": "=",
            "tails": 2,
        }
    )
    assert label == P_VALUE_MISMATCH
    assert evidence["p_recomputed"] == uncorrected


def test_greenhouse_geisser_example_from_pmc9316194_can_print_a_smaller_p():
    uncorrected = f_survival(0.02, 2, 38)
    assert abs(uncorrected - 0.980) < 0.0005
    assert 0.930 < uncorrected
    label, evidence = pvalue_result(
        {
            "check": "pvalue",
            "test": "f",
            "statistic": "0.02",
            "df": 2,
            "df2": 38,
            "p": "0.930",
            "comparison": "=",
        }
    )
    assert label == P_VALUE_MISMATCH
    assert evidence["p_recomputed"] == uncorrected
    corrected = f_survival(0.02, 2 * 0.63, 38 * 0.63)
    assert abs(corrected - 0.930) < 0.0005


def test_tukey_example_from_pmc9316194_still_mismatches_the_uncorrected_t():
    uncorrected = student_t_two_tailed(2.71, 44)
    assert uncorrected < 0.025
    label, evidence = pvalue_result(
        {
            "check": "pvalue",
            "test": "t",
            "statistic": "2.71",
            "df": 44,
            "p": "0.025",
            "comparison": "=",
            "tails": 2,
        }
    )
    assert label == P_VALUE_MISMATCH
    assert evidence["p_recomputed"] == uncorrected


def _confirm_flag(session, item_id: str, *, label: str, quote: str, evidence: dict) -> str:
    paper_item = session.get(Item, item_id)
    paper = session.get(Paper, paper_item.paper_id)
    contributor = Contributor(
        id=new_id(),
        github_id=new_id(),
        github_login=f"flag-{new_id()[:8]}",
        github_created_at=utcnow() - timedelta(days=400),
        created_at=utcnow(),
        fields=[],
        kinds=[],
        recency="any",
        test_correct=3,
        test_total=3,
    )
    session.add(contributor)
    session.flush()
    lease = Lease(
        id=new_id(),
        contributor_id=contributor.id,
        item_id=item_id,
        created_at=utcnow(),
        expires_at=utcnow() + timedelta(minutes=30),
        submitted_at=utcnow(),
    )
    session.add(lease)
    session.flush()
    submission = Submission(
        id=new_id(),
        contributor_id=contributor.id,
        item_id=item_id,
        lease_id=lease.id,
        model="test-model",
        quote=quote,
        extraction={"check": "pvalue"},
        bot_label=label,
        server_label=label,
        server_evidence=evidence,
        fingerprint=new_id(),
        created_at=utcnow(),
        touched_at=utcnow(),
        in_confirmed_result=True,
    )
    session.add(submission)
    now = utcnow()
    paper_item.confirmed_label = label
    paper_item.confirmed_quote = quote
    paper_item.confirmed_evidence = evidence
    paper_item.confirmed_fingerprint = submission.fingerprint
    paper_item.confirmed_at = now
    paper_item.supporter_count = 1
    paper_item.confirmed_contributor_ids = [contributor.id]
    paper.confirmed_at = now
    session.commit()
    return submission.id


def test_list_and_dry_run_leave_confirmed_pvalue_flags_in_place(client):
    item_id = add_paper(
        client,
        doi="10.9/pmc-holm",
        field="psychology",
        texts=[("statistic", HOLM_QUOTE), ("statistic", "The treated group had a mean score of 5.20 (N = 10).")],
    )[0]
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/pmc-holm"))
        paper.pmcid = "PMC13772524"
        session.commit()
        submission_id = _confirm_flag(
            session,
            item_id,
            label=SIGNIFICANCE_THRESHOLD_MISMATCH,
            quote=HOLM_QUOTE,
            evidence={
                "check": "pvalue",
                "p_reported": "0.066",
                "p_recomputed": 0.022,
            },
        )
        listed = confirmed_pvalue_flags(session, pmcid="13772524")
        assert [row["item_id"] for row in listed] == [item_id]
        dry = reopen_confirmed_pvalue_flags(
            session,
            client.app.state.storage,
            client.app.state.settings,
            pmcid="PMC13772524",
            dry_run=True,
        )
        assert dry["dry_run"] is True
        assert dry["reopened"] == 0
        session.rollback()
        item = session.get(Item, item_id)
        paper = session.get(Paper, paper.id)
        submission = session.get(Submission, submission_id)
        assert item.confirmed_label == SIGNIFICANCE_THRESHOLD_MISMATCH
        assert paper.confirmed_at is not None
        assert submission.voided_at is None
    finally:
        session.close()


def test_reopen_voids_only_the_selected_confirmed_pvalue_flag(client):
    ids = add_paper(
        client,
        doi="10.9/pmc-gg",
        field="psychology",
        texts=[
            ("statistic", GG_QUOTE),
            ("statistic", "The treated group had a mean score of 5.23 (N = 10) on the integer scale."),
        ],
    )
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/pmc-gg"))
        paper.pmcid = "PMC9316194"
        session.commit()
        flag_id, grim_id = ids
        submission_id = _confirm_flag(
            session,
            flag_id,
            label=P_VALUE_MISMATCH,
            quote=GG_QUOTE,
            evidence={"check": "pvalue", "p_reported": "0.930", "p_recomputed": 0.980},
        )
        grim = session.get(Item, grim_id)
        grim.confirmed_label = "statistically_impossible"
        grim.confirmed_at = utcnow()
        grim.confirmed_quote = grim.text
        session.commit()
        listed = confirmed_pvalue_flags(session, doi="10.9/pmc-gg")
        assert [row["item_id"] for row in listed] == [flag_id]
        result = reopen_confirmed_pvalue_flags(
            session,
            client.app.state.storage,
            client.app.state.settings,
            item_ids=[flag_id],
            dry_run=False,
        )
        session.commit()
        assert result["reopened"] == 1
        item = session.get(Item, flag_id)
        paper = session.get(Paper, paper.id)
        submission = session.get(Submission, submission_id)
        grim = session.get(Item, grim_id)
        assert item.confirmed_at is None
        assert item.confirmed_label is None
        assert paper.confirmed_at is None
        assert submission.voided_at is not None
        assert submission.void_reason == REOPEN_VOID_REASON
        assert grim.confirmed_label == "statistically_impossible"
        weights = client.app.state.settings
        assert weights.clean_pass_weight == 5
        assert weights.flag_weight == 8
    finally:
        session.close()


def test_reopen_requires_a_selector_and_ignores_other_flags(client):
    session = client.app.state.Session()
    try:
        try:
            reopen_confirmed_pvalue_flags(
                session,
                client.app.state.storage,
                client.app.state.settings,
                dry_run=True,
            )
            raise AssertionError("reopen without a selector should fail")
        except ApiError as exc:
            assert exc.code == "selector_required"
        assert normalize_pmcid("pmc9316194") == "PMC9316194"
    finally:
        session.close()


def test_pvalue_flags_cli_parser_lists_and_refuses_a_bare_reopen(client, monkeypatch, capsys):
    from publicpapers.jobs import items as items_job

    item_id = add_paper(
        client,
        doi="10.9/cli-p",
        field="psychology",
        texts=[("statistic", HOLM_QUOTE)],
    )[0]
    session = client.app.state.Session()
    try:
        paper = session.scalar(select(Paper).where(Paper.doi == "10.9/cli-p"))
        paper.pmcid = "PMC13772524"
        session.commit()
        _confirm_flag(
            session,
            item_id,
            label=SIGNIFICANCE_THRESHOLD_MISMATCH,
            quote=HOLM_QUOTE,
            evidence={"check": "pvalue", "p_reported": "0.066", "p_recomputed": 0.022},
        )
    finally:
        session.close()

    settings = client.app.state.settings
    monkeypatch.setattr(items_job, "get_settings", lambda: settings)
    monkeypatch.setattr(items_job, "make_engine", lambda _url: client.app.state.engine)
    monkeypatch.setattr(items_job, "init_db", lambda _engine: None)
    monkeypatch.setattr(items_job, "make_session_factory", lambda _engine: client.app.state.Session)
    monkeypatch.setattr(
        items_job,
        "build_storage",
        lambda *_args, **_kwargs: client.app.state.storage,
    )
    assert items_job.main(["pvalue-flags", "--pmcid", "PMC13772524"]) == 0
    listed = capsys.readouterr().out
    assert "listed 1 confirmed p-value flags" in listed
    assert item_id in listed
    assert items_job.main(["pvalue-flags", "--reopen", "--dry-run"]) == 1
    refused = capsys.readouterr().out
    assert "DOI, PMCID, paper id, or item id" in refused
    assert items_job.main(["pvalue-flags", "--pmcid", "PMC13772524", "--reopen", "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert "would reopen 1 confirmed p-value flags" in preview
    session = client.app.state.Session()
    try:
        item = session.get(Item, item_id)
        assert item.confirmed_label == SIGNIFICANCE_THRESHOLD_MISMATCH
    finally:
        session.close()
