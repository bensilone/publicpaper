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
from urllib.parse import urlparse

from sqlalchemy.orm import Session

from publicpapers.models import UptimeCheck
from publicpapers.service import new_id, utcnow
from publicpapers.uptime.classify import (
    CATALOG_STATUSES,
    ProbeResult,
    api_content_ok,
    combine_site_state,
    url_record_state,
)
from publicpapers.uptime.fetch import TIMEOUT_SECONDS, probe_url
from publicpapers.uptime.sites import SITES, Site
from publicpapers.uptime.summary import prune_old_checks, write_snapshot

log = logging.getLogger("publicpapers.uptime")

WORKERS = 10
RETRIES = 2
BACKOFF_SECONDS = (0.4, 1.0)
SITE_GAP_SECONDS = 0.15
ROUND_BUDGET_SECONDS = 540

ProbeFn = Callable[..., ProbeResult]


def check_url(url: str, probe: ProbeFn, *, retries: int = RETRIES, method: str = "GET") -> ProbeResult:
    last = _call_probe(probe, url, method)
    for attempt in range(retries):
        if not last.retryable:
            return last
        time.sleep(BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)])
        last = _call_probe(probe, url, method)
    return last


def check_site(site: Site, probe: ProbeFn) -> tuple[ProbeResult, ProbeResult, list[tuple[str, str, ProbeResult]], str]:
    home = check_url(site.homepage, probe)
    time.sleep(SITE_GAP_SECONDS)
    article = check_url(site.article, probe)
    _log_catalog_error(site, "home", site.homepage, home)
    _log_catalog_error(site, "article", site.article, article)
    extras: list[tuple[str, str, ProbeResult]] = []
    if _needs_extra_probes(home, article):
        extras = _extra_probes(site, probe)
    edge = tuple(item[2] for item in extras if item[0] != "health")
    api = next((item[2] for item in extras if item[0] == "health"), None)
    state = combine_site_state(home, article, edge, api)
    return home, article, extras, state


def run_check_round(
    session: Session,
    *,
    probe: ProbeFn | None = None,
    sites: tuple[Site, ...] | None = None,
    now: datetime | None = None,
    workers: int = WORKERS,
) -> dict:
    probe = probe or (lambda url, method="GET": probe_url(url, timeout=TIMEOUT_SECONDS, method=method))
    catalog = sites or SITES
    checked_at = now or utcnow()
    round_id = new_id()
    started = time.monotonic()
    results: list[tuple[Site, ProbeResult, ProbeResult, list[tuple[str, str, ProbeResult]], str]] = []

    def _one(site: Site):
        if time.monotonic() - started > ROUND_BUDGET_SECONDS:
            timeout = ProbeResult("fail", None, None, "timeout", False)
            return site, timeout, timeout, [], "down"
        return (site, *check_site(site, probe))

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(_one, site) for site in catalog]
        for future in as_completed(futures):
            results.append(future.result())

    for site, home, article, extras, site_state in results:
        session.add(_row(round_id, checked_at, site, "home", site.homepage, home, site_state))
        session.add(_row(round_id, checked_at, site, "article", site.article, article, site_state))
        for role, url, result in extras:
            session.add(_row(round_id, checked_at, site, role, url, result, site_state))
    session.flush()
    pruned = prune_old_checks(session, now=checked_at)
    summary = write_snapshot(session, now=checked_at)
    session.commit()
    elapsed = time.monotonic() - started
    counts = summary.get("counts") or {}
    log.info(
        "uptime round=%s sites=%s down=%s degraded=%s reachable=%s blocked=%s pruned=%s elapsed=%.1f",
        round_id,
        len(results),
        counts.get("down", 0),
        counts.get("degraded", 0),
        counts.get("reachable", 0),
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


def extra_probe_urls(site: Site) -> list[tuple[str, str]]:
    parsed = urlparse(site.homepage)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    urls = [
        ("head", site.homepage),
        ("robots", f"{origin}/robots.txt"),
        ("favicon", f"{origin}/favicon.ico"),
    ]
    if site.health:
        urls.append(("health", site.health))
    # Keep catalog order and drop duplicates.
    seen: set[str] = set()
    unique = []
    for role, url in urls:
        if url in seen:
            continue
        seen.add(url)
        unique.append((role, url))
    return unique


def _needs_extra_probes(home: ProbeResult, article: ProbeResult) -> bool:
    primary = (home, article)
    if all(item.state in {"up", "slow"} for item in primary):
        return False
    return True


def _extra_probes(site: Site, probe: ProbeFn) -> list[tuple[str, str, ProbeResult]]:
    extras = []
    for role, url in extra_probe_urls(site):
        method = "HEAD" if role == "head" else "GET"
        result = check_url(url, probe, method=method)
        if role == "head" and result.status_code in {405, 501}:
            result = check_url(url, probe, method="GET")
        if role == "health" and result.state in {"up", "slow"} and not api_content_ok(result):
            result = ProbeResult("blocked", result.status_code, result.response_ms, "invalid_api", False, result.body)
        extras.append((role, url, result))
        # Keep going after a robots/favicon/HEAD 200. Those can be CDN cache.
        # Stop early only when the service API itself returned valid JSON.
        if role == "health" and api_content_ok(result):
            break
        time.sleep(SITE_GAP_SECONDS)
    return extras


def _call_probe(probe: ProbeFn, url: str, method: str) -> ProbeResult:
    try:
        return probe(url, method)
    except TypeError:
        return probe(url)


def _log_catalog_error(site: Site, role: str, url: str, result: ProbeResult) -> None:
    if result.status_code in CATALOG_STATUSES:
        log.warning(
            "uptime catalog error site=%s role=%s status=%s url=%s",
            site.id,
            role,
            result.status_code,
            url,
        )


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
