"""Empty-live confirmation, kept after the finish-first assignment revert."""

from datetime import timedelta

from sqlalchemy import select

from publicpapers.config import CLEAN_PASS_WEIGHT, FLAG_WEIGHT, Settings
from publicpapers.models import Item, Paper
from publicpapers.service import (
    confirm_papers_without_live_items,
    paper_ready_to_confirm,
    recompute_paper,
    utcnow,
)
from tests.test_api import MEAN_OK, add_paper


def test_empty_live_confirmation_leaves_thresholds_unchanged(monkeypatch):
    monkeypatch.delenv("PUBLICPAPERS_CLEAN_PASS_WEIGHT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_FLAG_WEIGHT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_MIN_MODEL_FAMILIES", raising=False)
    settings = Settings()
    assert settings.clean_pass_weight == CLEAN_PASS_WEIGHT == 3
    assert settings.flag_weight == FLAG_WEIGHT == 4
    assert settings.min_model_families == 2
    assert settings.active_frontier_size == 25
    assert settings.test_item_rate == 0.1


def test_zero_live_countable_items_confirm_the_paper(client):
    items = add_paper(
        client,
        doi="10.9/empty-live",
        field="biology",
        texts=[
            ("statistic", MEAN_OK),
            ("discovery", "Lead-Id: empty-live"),
        ],
    )
    session = client.app.state.Session()
    try:
        item = session.get(Item, items[0])
        paper = session.get(Paper, item.paper_id)
        item.confirmed_at = utcnow()
        item.retired_at = utcnow()
        session.flush()
        recompute_paper(session, paper, utcnow())
        session.commit()
        paper = session.get(Paper, paper.id)
        assert paper.confirmed_at is not None
        stored = list(session.scalars(select(Item).where(Item.paper_id == paper.id)))
        assert paper_ready_to_confirm(stored)
    finally:
        session.close()


def test_excluded_kind_confirmation_alone_does_not_confirm_the_paper(client):
    items = add_paper(
        client,
        doi="10.9/empty-excluded",
        field="biology",
        texts=[("discovery", "Lead-Id: excluded-only")],
    )
    session = client.app.state.Session()
    try:
        item = session.get(Item, items[0])
        paper = session.get(Paper, item.paper_id)
        item.confirmed_at = utcnow()
        session.flush()
        recompute_paper(session, paper, utcnow())
        session.commit()
        assert session.get(Paper, paper.id).confirmed_at is None
    finally:
        session.close()


def test_confirm_empty_cli_dry_run_writes_nothing(client):
    items = add_paper(
        client,
        doi="10.9/empty-cli",
        field="biology",
        texts=[
            ("statistic", MEAN_OK),
            ("question_extraction", "Passage: leftover question."),
        ],
    )
    session = client.app.state.Session()
    try:
        item = session.get(Item, items[0])
        paper = session.get(Paper, item.paper_id)
        item.confirmed_at = utcnow() - timedelta(minutes=1)
        item.retired_at = utcnow()
        session.commit()
        preview = confirm_papers_without_live_items(session, dry_run=True)
        session.rollback()
        assert paper.id in preview["paper_ids"]
        assert session.get(Paper, paper.id).confirmed_at is None
        applied = confirm_papers_without_live_items(session, dry_run=False)
        session.commit()
        assert paper.id in applied["paper_ids"]
        assert session.get(Paper, paper.id).confirmed_at is not None
        again = confirm_papers_without_live_items(session, dry_run=False)
        session.commit()
        assert again["matched"] == 0
    finally:
        session.close()
