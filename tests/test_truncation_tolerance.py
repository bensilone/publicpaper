"""Truncation tolerance for printed values versus recomputed ones.

Unset or 0 leaves every outcome byte-identical to the half-up rounding bins.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

from sqlalchemy import select

from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.runner import run_check
from publicpapers.checks.truncation import (
    double_round,
    override_truncation_tolerance,
    relative_gap,
    truncation_detail,
)
from publicpapers.jobs.submissions import main as submissions_main
from publicpapers.labels import CONSISTENT, CONSISTENT_TRUNCATION, INCONSISTENT, labels_for_kind
from publicpapers.models import Contributor, Item, Lease, Submission
from publicpapers.service import new_id, utcnow
from publicpapers.truncation_replay import format_replay_report, replay_truncation
from tests.test_api import add_paper, make_user

# Frozen outputs from the half-up rounding bins, before the tolerance existed.
BASELINE = [
    (
        {
            "check": "pct_count",
            "location": "Table 2",
            "total": "120",
            "rows": [{"count": "48", "percent": "40.0"}, {"count": "72", "percent": "60.0"}],
        },
        '{"evidence": {"check": "pct_count", "consistent": true, "summary": "Recomputed percentages and totals from the printed counts.", "total": "120"}, "label": "consistent"}',
    ),
    (
        {
            "check": "pct_count",
            "location": "Table 2",
            "total": "120",
            "rows": [{"count": "60", "percent": "40"}],
        },
        '{"evidence": {"check": "pct_count", "consistent": false, "summary": "Recomputed percentages: 40% of 120 does not meet count 60.", "total": "120"}, "label": "inconsistent"}',
    ),
    (
        {
            "check": "pct_count",
            "location": "Table 1",
            "total": "72",
            "rows": [{"count": "10", "percent": "13.8"}],
        },
        '{"evidence": {"check": "pct_count", "consistent": false, "summary": "Recomputed percentages: 13.8% of 72 does not meet count 10.", "total": "72"}, "label": "inconsistent"}',
    ),
    (
        {
            "check": "pct_count",
            "location": "Table 1",
            "total": "1000",
            "rows": [{"count": "19", "percent": "1"}],
        },
        '{"evidence": {"check": "pct_count", "consistent": false, "summary": "Recomputed percentages: 1% of 1000 does not meet count 19.", "total": "1000"}, "label": "inconsistent"}',
    ),
    (
        {
            "check": "pct_count",
            "location": "Table 1",
            "total": "1000",
            "rows": [{"count": "1019", "percent": "101"}],
        },
        '{"evidence": {"check": "pct_count", "consistent": false, "summary": "Recomputed percentages: 101% of 1000 does not meet count 1019.", "total": "1000"}, "label": "inconsistent"}',
    ),
    (
        {
            "check": "flow_count",
            "location": "Figure 1",
            "relations": [{"count": "10", "percent": "13.8", "of": "72"}],
            "sums": [],
        },
        '{"evidence": {"check": "flow_count", "consistent": false, "summary": "Recomputed flow: 10 is not 13.8% of 72."}, "label": "inconsistent"}',
    ),
    (
        {
            "check": "regression_row",
            "location": "Table 3",
            "beta": "0.42",
            "se": "0.11",
            "test": "z",
            "statistic": "2.10",
            "ci_low": "0.20",
            "ci_high": "0.64",
        },
        '{"evidence": {"beta": "0.42", "check": "regression_row", "ci_high": "0.64", "ci_low": "0.20", "consistent": false, "crit": "1.96", "df": null, "se": "0.11", "summary": "Recomputed regression row: z is not beta / SE.", "test": "z"}, "label": "inconsistent"}',
    ),
    (
        {
            "check": "diagnostic",
            "location": "Table 6",
            "tp": "10",
            "fn": "62",
            "sens": "13.8",
        },
        '{"evidence": {"check": "diagnostic", "consistent": false, "fn": "62", "sens": "13.8", "summary": "Recomputed diagnostic counts: sens 13.8 does not match the printed counts.", "tp": "10"}, "label": "diagnostic_mismatch"}',
    ),
]


def _run(data: dict):
    kind = "table"
    normalized = normalize_extraction(data, kind)
    return run_check(normalized)


def _blob(data: dict) -> str:
    label, evidence = _run(data)
    return json.dumps({"label": label, "evidence": evidence}, sort_keys=True, default=str)


def test_unset_or_zero_tolerance_is_byte_identical_to_rounding_bins(monkeypatch):
    monkeypatch.delenv("PUBLICPAPERS_TRUNCATION_TOLERANCE", raising=False)
    for data, expected in BASELINE:
        assert _blob(data) == expected
    monkeypatch.setenv("PUBLICPAPERS_TRUNCATION_TOLERANCE", "0")
    for data, expected in BASELINE:
        assert _blob(data) == expected
    with override_truncation_tolerance(0):
        for data, expected in BASELINE:
            assert _blob(data) == expected


def test_examples_at_one_percent():
    exact_pct = Decimal(10) / Decimal(72) * Decimal(100)
    gap = relative_gap(Decimal("13.8"), exact_pct)
    assert gap is not None and gap < Decimal("0.01")
    assert truncation_detail("13.8", exact_pct, tolerance=Decimal("0.01")) is not None

    gap_101 = relative_gap(Decimal("101"), Decimal("101.9"))
    assert gap_101 is not None and abs(gap_101 - Decimal("0.9") / Decimal("101.9")) < Decimal("1e-12")
    assert truncation_detail("101", Decimal("101.9"), tolerance=Decimal("0.01")) is not None

    gap_1 = relative_gap(Decimal("1"), Decimal("1.9"))
    assert gap_1 is not None and gap_1 > Decimal("0.4")
    assert truncation_detail("1", Decimal("1.9"), tolerance=Decimal("0.01")) is None

    assert truncation_detail("0", Decimal(0), tolerance=Decimal("0.01")) is None
    assert truncation_detail("0.1", Decimal(0), tolerance=Decimal("0.01")) is None


def test_double_rounding_can_match_when_truncation_does_not():
    exact = Decimal("0.4446")
    assert truncation_detail("0.45", exact, tolerance=Decimal("0.02")) is not None
    detail = truncation_detail("0.45", exact, tolerance=Decimal("0.02"))
    assert detail is not None
    assert detail["convention"] == "double_rounding"
    assert double_round(exact, 2) == Decimal("0.45")
    # 1% is below the relative gap, so the same printed value stays out.
    assert truncation_detail("0.45", exact, tolerance=Decimal("0.01")) is None


def test_item_00032a61_ten_of_seventy_two_printed_as_13_8():
    data = {
        "check": "pct_count",
        "location": "Table 1",
        "total": "72",
        "rows": [{"count": "10", "percent": "13.8"}],
    }
    off, off_evidence = _run(data)
    assert off == INCONSISTENT
    assert "note" not in off_evidence
    with override_truncation_tolerance("0.01"):
        label, evidence = _run(data)
    assert label == CONSISTENT
    assert evidence["note"] == CONSISTENT_TRUNCATION
    assert evidence["consistent"] is True
    # The top-level result stays consistent. The sub-label is not a bot result.
    assert CONSISTENT_TRUNCATION not in labels_for_kind("table")


def test_small_and_large_relative_gaps_on_pct_count():
    small = {
        "check": "pct_count",
        "location": "Table 1",
        "total": "1000",
        "rows": [{"count": "1019", "percent": "101"}],
    }
    large = {
        "check": "pct_count",
        "location": "Table 1",
        "total": "1000",
        "rows": [{"count": "19", "percent": "1"}],
    }
    with override_truncation_tolerance("0.01"):
        assert _run(small)[0] == CONSISTENT
        assert _run(large)[0] == INCONSISTENT
        flow, flow_evidence = _run(
            {
                "check": "flow_count",
                "location": "Figure 1",
                "relations": [{"count": "10", "percent": "13.8", "of": "72"}],
                "sums": [],
            }
        )
        assert flow == CONSISTENT
        assert flow_evidence["note"] == CONSISTENT_TRUNCATION


def test_ratio_and_regression_standard_error_truncation():
    diagnostic = {
        "check": "diagnostic",
        "location": "Table 6",
        "tp": "10",
        "fn": "62",
        "sens": "13.8",
    }
    # SE 2.69 is truncated from 10.0 / 3.708 = 2.69687..., a 0.25% gap.
    regression = {
        "check": "regression_row",
        "location": "Table 3",
        "beta": "10.00",
        "se": "2.69",
        "test": "z",
        "statistic": "3.708",
    }
    off_diag, _ = _run(diagnostic)
    off_reg, _ = _run(regression)
    assert off_diag != CONSISTENT
    assert off_reg == INCONSISTENT
    with override_truncation_tolerance("0.01"):
        diag, diag_evidence = _run(diagnostic)
        reg, reg_evidence = _run(regression)
    assert diag == CONSISTENT
    assert diag_evidence["note"] == CONSISTENT_TRUNCATION
    assert reg == CONSISTENT
    assert reg_evidence["note"] == CONSISTENT_TRUNCATION


def _confirm_item(session, item_id: str, extraction: dict, quote: str, label: str, evidence: dict) -> None:
    item = session.get(Item, item_id)
    contributor = session.scalar(select(Contributor).limit(1))
    lease = Lease(
        id=new_id(),
        contributor_id=contributor.id,
        item_id=item_id,
        created_at=utcnow(),
        expires_at=utcnow(),
        submitted_at=utcnow(),
    )
    session.add(lease)
    session.flush()
    fingerprint = "trunc-" + item_id[:8]
    session.add(
        Submission(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=item_id,
            lease_id=lease.id,
            model="test-model",
            quote=quote,
            extraction=extraction,
            bot_label="consistent",
            server_label=label,
            server_evidence=evidence,
            fingerprint=fingerprint,
            in_confirmed_result=True,
            created_at=utcnow(),
            touched_at=utcnow(),
        )
    )
    item.confirmed_label = label
    item.confirmed_fingerprint = fingerprint
    item.confirmed_quote = quote
    item.confirmed_evidence = evidence
    item.confirmed_at = utcnow()
    item.supporter_count = 1


def test_replay_is_read_only_and_reports_flips(client):
    quote = "Table 1. 10 of 72 (13.8%)."
    item_ids = add_paper(
        client,
        doi="10.9/truncation-replay",
        field="biology",
        texts=[("table", quote), ("table", "Table 1. 19 of 1000 (1%).")],
    )
    make_user(client, "truncation-replay")
    session = client.app.state.Session()
    try:
        extraction_flip = {
            "check": "pct_count",
            "location": "Table 1",
            "total": "72",
            "rows": [{"count": "10", "percent": "13.8"}],
        }
        extraction_stay = {
            "check": "pct_count",
            "location": "Table 1",
            "total": "1000",
            "rows": [{"count": "19", "percent": "1"}],
        }
        _confirm_item(
            session,
            item_ids[0],
            extraction_flip,
            quote,
            INCONSISTENT,
            {"check": "pct_count", "consistent": False, "total": "72", "summary": "x"},
        )
        _confirm_item(
            session,
            item_ids[1],
            extraction_stay,
            "Table 1. 19 of 1000 (1%).",
            INCONSISTENT,
            {"check": "pct_count", "consistent": False, "total": "1000", "summary": "x"},
        )
        session.commit()
        before = {
            item.id: (item.confirmed_label, json.dumps(item.confirmed_evidence, sort_keys=True))
            for item in session.scalars(select(Item).where(Item.id.in_(item_ids)))
        }
        result = replay_truncation(session, batch_size=1)
        session.rollback()
        after = {
            item.id: (item.confirmed_label, json.dumps(item.confirmed_evidence, sort_keys=True))
            for item in session.scalars(select(Item).where(Item.id.in_(item_ids)))
        }
        paper_id = session.get(Item, item_ids[0]).paper_id
    finally:
        session.close()
    assert before == after
    assert result["flips"]["0.01"].get("pct_count") == 1
    # 13.8 versus 13.888... is a 0.64% gap, so 0.5% does not accept it.
    assert result["flips"]["0.005"].get("pct_count") in (None, 0)
    # The 1.9% printed as 1% item stays inconsistent, so the paper keeps a flag.
    assert paper_id not in result["papers_losing_substantive_flags"]["0.01"]
    assert result["examples"]
    assert result["examples"][0]["printed"] == "13.8"
    report = format_replay_report(result)
    assert "wrote" not in report
    assert "pct_count" in report


def test_replay_cli_writes_nothing(client, tmp_path, monkeypatch, capsys):
    url = client.app.state.settings.database_url
    if url.startswith("sqlite") and ":memory:" in url:
        # A second engine cannot see the in-memory database. The session
        # replay above covers that case; this checks the command wiring.
        db_path = tmp_path / "replay.db"
        url = f"sqlite+pysqlite:///{db_path}"
        from publicpapers.db import init_db, make_engine

        engine = make_engine(url)
        init_db(engine)
        engine.dispose()
    monkeypatch.setattr(
        "publicpapers.jobs.submissions.get_settings",
        lambda: client.app.state.settings,
    )
    assert submissions_main(["truncation-replay", "--database-url", url, "--batch-size", "1"]) == 0
    printed = capsys.readouterr().out
    assert "truncation replay (read-only)" in printed
    assert "truncation-replay wrote nothing" in printed
    assert "T=0.01" in printed


def test_join_text_notes_tolerance_is_off_by_default():
    text = Path("join.txt").read_text(encoding="utf-8")
    assert "PUBLICPAPERS_TRUNCATION_TOLERANCE is off by default" in text
    assert "fraud" not in text.casefold()
