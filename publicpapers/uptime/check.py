"""One hourly round of homepage and article checks.

Sites run in a bounded pool. Each URL is retried twice with a short backoff
before a failure is recorded. The round is meant to finish well under the
Cloud Run job timeout.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from sqlalchemy.orm import Session

from publicpapers.models import UptimeCheck
from publicpapers.service import new_id, utcnow
from publicpapers.uptime.classify import ProbeResult, combine_site_state, url_record_state
from publicpapers.uptime.fetch import TIMEOUT_SECONDS, probe_url
from publicpapers.uptime.sites import SITES, Site
from publicpapers.uptime.summary import prune_old_checks, write_snapshot

log = logging.getLogger("publicpapers.uptime")

WORKERS = 10
RETRIES = 2
BACKOFF_SECONDS = (0.4, 1.0)
SITE_GAP_SECONDS = 0.15
ROUND_BUDGET_SECONDS = 540

ProbeFn = Callable[[str], ProbeResult]


def check_url(url: str, probe: ProbeFn, *, retries: int = RETRIES) -> ProbeResult:
    last = probe(url)
    for attempt in range(retries):
        if not last.retryable:
            return last
        time.sleep(BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)])
        last = probe(url)
    return last


def check_site(site: Site, probe: ProbeFn) -> tuple[ProbeResult, ProbeResult, str]:
    home = check_url(site.homepage, probe)
    time.sleep(SITE_GAP_SECONDS)
    article = check_url(site.article, probe)
    return home, article, combine_site_state(home, article)


def run_check_round(
    session: Session,
    *,
    probe: ProbeFn | None = None,
    sites: tuple[Site, ...] | None = None,
    now: datetime | None = None,
    workers: int = WORKERS,
) -> dict:
    probe = probe or (lambda url: probe_url(url, timeout=TIMEOUT_SECONDS))
    catalog = sites or SITES
    checked_at = now or utcnow()
    round_id = new_id()
    started = time.monotonic()
    results: list[tuple[Site, ProbeResult, ProbeResult, str]] = []

    def _one(site: Site):
        if time.monotonic() - started > ROUND_BUDGET_SECONDS:
            timeout = ProbeResult("fail", None, None, "timeout", False)
            return site, timeout, timeout, "down"
        return (site, *check_site(site, probe))

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(_one, site) for site in catalog]
        for future in as_completed(futures):
            results.append(future.result())

    for site, home, article, site_state in results:
        session.add(
            _row(round_id, checked_at, site, "home", site.homepage, home, site_state)
        )
        session.add(
            _row(round_id, checked_at, site, "article", site.article, article, site_state)
        )
    session.flush()
    pruned = prune_old_checks(session, now=checked_at)
    summary = write_snapshot(session, now=checked_at)
    session.commit()
    elapsed = time.monotonic() - started
    counts = summary.get("counts") or {}
    log.info(
        "uptime round=%s sites=%s down=%s degraded=%s blocked=%s pruned=%s elapsed=%.1f",
        round_id,
        len(results),
        counts.get("down", 0),
        counts.get("degraded", 0),
        counts.get("blocked", 0),
        pruned,
        elapsed,
    )
    return {
        "round_id": round_id,
        "checked_at": checked_at.isoformat(),
        "sites": len(results),
        "pruned": pruned,
        "elapsed_seconds": round(elapsed, 2),
        "counts": counts,
    }


def _row(
    round_id: str,
    checked_at: datetime,
    site: Site,
    role: str,
    url: str,
    result: ProbeResult,
    site_state: str,
) -> UptimeCheck:
    return UptimeCheck(
        id=new_id(),
        round_id=round_id,
        checked_at=checked_at,
        site_id=site.id,
        url=url,
        url_role=role,
        state=url_record_state(result),
        site_state=site_state,
        http_status=result.status_code,
        response_ms=result.response_ms,
        error_type=result.error_type,
    )
