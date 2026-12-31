"""Finish-first assignment bands, the open-paper cap, and empty-live confirmation."""

from datetime import timedelta

from sqlalchemy import select

from publicpapers.config import CLEAN_PASS_WEIGHT, FLAG_WEIGHT, Settings
from publicpapers.models import Item, Paper
from publicpapers.service import (
    confirm_papers_without_live_items,
    paper_ready_to_confirm,
    recompute_paper,
    reset_frontier_cache,
    utcnow,
)
from tests.test_api import MEAN_OK, add_paper, auth, make_user
from tests.test_frontier import _confirm_item, _draw, _paper_id, _seed_touch, _submit


def _touch_paper(client, login: str, item_id: str) -> None:
    make_user(client, login)
    _seed_touch(client, login, item_id)


def test_finish_first_defaults_leave_confirmation_thresholds_unchanged(monkeypatch):
    monkeypatch.delenv("PUBLICPAPERS_CLEAN_PASS_WEIGHT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_FLAG_WEIGHT", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_MIN_MODEL_FAMILIES", raising=False)
    monkeypatch.delenv("PUBLICPAPERS_MAX_OPEN_PAPERS", raising=False)
    settings = Settings()
    assert settings.clean_pass_weight == CLEAN_PASS_WEIGHT == 3
    assert settings.flag_weight == FLAG_WEIGHT == 4
    assert settings.min_model_families == 2
    assert settings.max_open_papers == 2000
    assert settings.active_frontier_size == 25
    assert settings.test_item_rate == 0.1


def test_band_a_is_assigned_before_later_bands(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 25
    close = add_paper(
        client,
        doi="10.9/band-a",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Close.")],
    )
    far = add_paper(
        client,
        doi="10.9/band-b",
        field="biology",
        texts=[
            ("statistic", MEAN_OK),
            ("statistic", MEAN_OK + " Far 1."),
            ("statistic", MEAN_OK + " Far 2."),
            ("statistic", MEAN_OK + " Far 3."),
            ("statistic", MEAN_OK + " Far 4."),
        ],
    )
    _touch_paper(client, "band-seed", close[0])
    _seed_touch(client, "band-seed", far[0])
    _confirm_item(client, close[0])
    make_user(client, "band-reader")
    drawn = {_draw(client, "band-reader")["id"] for _ in range(8)}
    assert drawn <= set(close)
    assert drawn.isdisjoint(set(far))


def test_choice_inside_a_band_is_random(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    papers = []
    make_user(client, "band-rand-seed")
    for index in range(6):
        item_id = add_paper(
            client,
            doi=f"10.9/band-rand-{index}",
            field="biology",
            texts=[("statistic", MEAN_OK)],
        )[0]
        _seed_touch(client, "band-rand-seed", item_id)
        papers.append(item_id)
    make_user(client, "band-rand-reader")
    seen = {_draw(client, "band-rand-reader")["id"] for _ in range(24)}
    assert len(seen) >= 2
    assert seen <= set(papers)


def test_ineligible_band_falls_through_to_the_next_band(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    close = add_paper(
        client,
        doi="10.9/band-fall-a",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    later = add_paper(
        client,
        doi="10.9/band-fall-b",
        field="biology",
        texts=[
            ("statistic", MEAN_OK),
            ("statistic", MEAN_OK + " Later 1."),
            ("statistic", MEAN_OK + " Later 2."),
            ("statistic", MEAN_OK + " Later 3."),
        ],
    )
    make_user(client, "fall-seed")
    _seed_touch(client, "fall-seed", close)
    _seed_touch(client, "fall-seed", later[0])
    make_user(client, "fall-reader")
    first = _draw(client, "fall-reader")
    assert first["id"] == close
    _submit(client, "fall-reader", close)
    nxt = _draw(client, "fall-reader")
    assert nxt["id"] in set(later)


def test_partial_agreement_counts_as_closer(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.active_frontier_size = 1
    partial = add_paper(
        client,
        doi="10.9/band-partial",
        field="biology",
        texts=[
            ("statistic", MEAN_OK),
            ("statistic", MEAN_OK + " Partial 1."),
            ("statistic", MEAN_OK + " Partial 2."),
        ],
    )
    raw = add_paper(
        client,
        doi="10.9/band-raw",
        field="biology",
        texts=[
            ("statistic", MEAN_OK),
            ("statistic", MEAN_OK + " Raw 1."),
            ("statistic", MEAN_OK + " Raw 2."),
        ],
    )
    make_user(client, "partial-seed")
    for item_id in partial:
        for index in range(4):
            login = f"partial-touch-{item_id[:8]}-{index}"
            make_user(client, login)
            _seed_touch(client, login, item_id)
    _seed_touch(client, "partial-seed", raw[0])
    make_user(client, "partial-reader")
    drawn = {_draw(client, "partial-reader")["id"] for _ in range(6)}
    assert drawn <= set(partial)
    assert drawn.isdisjoint(set(raw))


def test_open_paper_cap_blocks_new_papers_but_not_open_ones(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 1.0
    settings.max_open_papers = 1
    opened = add_paper(
        client,
        doi="10.9/cap-open",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    unchecked = add_paper(
        client,
        doi="10.9/cap-unchecked",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    _touch_paper(client, "cap-seed", opened)
    reset_frontier_cache()
    make_user(client, "cap-reader")
    drawn = {_draw(client, "cap-reader")["id"] for _ in range(6)}
    assert drawn == {opened}
    assert unchecked not in drawn


def test_cap_does_not_return_empty_when_open_work_exists(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0.05
    settings.frontier_assignment_rate = 1.0
    settings.max_open_papers = 1
    opened = add_paper(
        client,
        doi="10.9/cap-work",
        field="biology",
        texts=[("statistic", MEAN_OK), ("statistic", MEAN_OK + " Still open.")],
    )
    _touch_paper(client, "cap-work-seed", opened[0])
    reset_frontier_cache()
    make_user(client, "cap-work-reader")
    assigned = client.post("/api/assignments", headers=auth("cap-work-reader"), json={})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["item"]["id"] in set(opened)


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


def test_unchecked_paper_stays_closed_when_the_cap_is_reached(client):
    settings = client.app.state.settings
    settings.corpus_open_rate = 0
    settings.frontier_assignment_rate = 0.0
    settings.max_open_papers = 1
    opened = add_paper(
        client,
        doi="10.9/cap-pool-open",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    unchecked = add_paper(
        client,
        doi="10.9/cap-pool-new",
        field="biology",
        texts=[("statistic", MEAN_OK)],
    )[0]
    _touch_paper(client, "cap-pool-seed", opened)
    reset_frontier_cache()
    make_user(client, "cap-pool-reader")
    drawn = _draw(client, "cap-pool-reader")
    assert drawn["id"] == opened
    assert drawn["id"] != unchecked
    assert _paper_id(client, drawn["id"]) == _paper_id(client, opened)
