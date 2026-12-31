"""Assignment ranking stays under budget at production-like volume."""

from __future__ import annotations

import time

import pytest
from sqlalchemy import func, select

from publicpapers.models import Contributor, Paper
from publicpapers.service import (
    _active_cohort_paper_ids,
    _choose_frontier_item,
    _open_paper_cap_reached,
    refresh_assignment_cohort_cache,
    reset_frontier_cache,
    utcnow,
)
from tests.test_api import make_user
from tests.test_frontier_rank_speed import _PAPERS, _seed_production_scale

_ASSIGNMENT_BUDGET_SECONDS = 1.0


def test_assignment_ranking_stays_under_budget_on_production_scale_postgres(client, monkeypatch):
    engine = client.app.state.engine
    if engine.dialect.name != "postgresql":
        pytest.skip("production-scale assignment ranking is a postgres check")
    _seed_production_scale(engine)
    reset_frontier_cache()
    settings = client.app.state.settings
    settings.active_frontier_size = 25
    settings.frontier_cache_ttl_seconds = 60.0
    settings.max_open_papers = 2000

    from publicpapers import service as service_mod

    calls = {"n": 0}
    original = service_mod._open_paper_progress

    def wrapped(session, settings=None):
        calls["n"] += 1
        return original(session, settings)

    monkeypatch.setattr(service_mod, "_open_paper_progress", wrapped)

    session = client.app.state.Session()
    try:
        open_papers = int(
            session.scalar(
                select(func.count()).select_from(Paper).where(Paper.confirmed_at.is_(None))
            )
            or 0
        )
        assert open_papers >= 10_000
        assert open_papers >= _PAPERS - 5

        started = time.perf_counter()
        cold = _active_cohort_paper_ids(session, settings)
        cold_seconds = time.perf_counter() - started
        assert cold
        assert calls["n"] == 0
        assert cold_seconds < _ASSIGNMENT_BUDGET_SECONDS, cold_seconds

        started = time.perf_counter()
        capped = _open_paper_cap_reached(session, settings)
        cap_seconds = time.perf_counter() - started
        assert capped is True
        assert cap_seconds < _ASSIGNMENT_BUDGET_SECONDS, cap_seconds

        refresh_assignment_cohort_cache(session, settings)
        session.commit()
        reset_frontier_cache()
        calls["n"] = 0

        started = time.perf_counter()
        warm = _active_cohort_paper_ids(session, settings)
        warm_seconds = time.perf_counter() - started
        assert len(warm) == 25
        assert calls["n"] == 0
        assert warm_seconds < _ASSIGNMENT_BUDGET_SECONDS, warm_seconds

        make_user(client, "rank-budget-reader")
        person = session.scalar(
            select(Contributor).where(Contributor.github_login == "rank-budget-reader")
        )
        started = time.perf_counter()
        chosen = _choose_frontier_item(session, person, settings, utcnow())
        frontier_seconds = time.perf_counter() - started
        print(
            "assignment_rank_budget "
            f"papers={open_papers} cold_s={cold_seconds:.3f} cap_s={cap_seconds:.3f} "
            f"warm_s={warm_seconds:.3f} frontier_s={frontier_seconds:.3f}",
            flush=True,
        )
        assert chosen is not None
        assert calls["n"] == 0
        assert frontier_seconds < _ASSIGNMENT_BUDGET_SECONDS, frontier_seconds
    finally:
        session.close()
