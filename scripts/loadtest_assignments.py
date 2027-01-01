#!/usr/bin/env python3
"""Load-test POST /api/assignments against a production-scale database.

The script can seed Postgres, refresh the assignment frontier when that
table exists, and report p50/p95 for concurrent assignment requests.

Examples:
  PYTHONPATH=. python scripts/loadtest_assignments.py --seed --requests 200 --concurrency 20
  PYTHONPATH=. python scripts/loadtest_assignments.py --base-url http://127.0.0.1:8000 --requests 200
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from sqlalchemy import create_engine, text


DEFAULT_PAPERS = 12700
DEFAULT_ITEMS = 850000
DEFAULT_SUBMISSIONS = 235000
DEFAULT_WORKERS = 40


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * pct
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return ordered[low] * (1.0 - weight) + ordered[high] * weight


def seed_database(engine, *, papers: int, items: int, submissions: int, workers: int) -> dict:
    items_per_paper = max(1, items // papers)
    submissions = min(submissions, papers * items_per_paper)
    started = time.perf_counter()
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
        conn.execute(text("GRANT ALL ON SCHEMA public TO public"))
    from publicpapers.db import init_db

    init_db(engine)
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO contributors (
                  id, github_id, github_login, github_created_at, created_at,
                  fields, kinds, recency, test_correct, test_total
                )
                SELECT
                  lpad(i::text, 36, 'c'),
                  'load-' || i,
                  'load-' || i,
                  TIMESTAMPTZ '2018-01-01',
                  NOW(),
                  '[]'::jsonb,
                  '[]'::jsonb,
                  'any',
                  3,
                  3
                FROM generate_series(1, :workers) AS s(i)
                """
            ),
            {"workers": workers},
        )
        conn.execute(
            text(
                """
                INSERT INTO contributors (
                  id, github_id, github_login, github_created_at, created_at,
                  fields, kinds, recency, test_correct, test_total
                ) VALUES (
                  '00000000-0000-0000-0000-000000000001',
                  'load-seed',
                  'load-seed',
                  TIMESTAMPTZ '2018-01-01',
                  NOW(),
                  '[]'::jsonb,
                  '[]'::jsonb,
                  'any',
                  3,
                  3
                )
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO papers (
                  id, doi, title, authors, year, field, source, public,
                  content_hash, storage_key, byte_size, retracted, created_at
                )
                SELECT
                  lpad(i::text, 36, '0'),
                  '10.9/load-' || i,
                  'Load paper ' || i,
                  '[]'::jsonb,
                  2019,
                  'biology',
                  'pmc_oa',
                  true,
                  'sha256:load',
                  '',
                  1,
                  false,
                  NOW()
                FROM generate_series(1, :papers) AS s(i)
                """
            ),
            {"papers": papers},
        )
        conn.execute(
            text(
                """
                INSERT INTO items (
                  id, paper_id, kind, position, text, is_hidden_test,
                  supporter_count, needs_text_repair, sample_key, confirmed_at
                )
                SELECT
                  lpad(((p.i - 1) * :per + k.n)::text, 36, '0'),
                  lpad(p.i::text, 36, '0'),
                  CASE WHEN k.n <= 2 THEN 'statistic' ELSE 'reference' END,
                  k.n,
                  'Item ' || p.i || '-' || k.n,
                  false,
                  0,
                  false,
                  (((p.i * :per + k.n) % 2147483646) + 1),
                  CASE WHEN k.n = 1 AND p.i % 40 = 0 THEN NOW() ELSE NULL END
                FROM generate_series(1, :papers) AS p(i)
                CROSS JOIN generate_series(1, :per) AS k(n)
                """
            ),
            {"papers": papers, "per": items_per_paper},
        )
        conn.execute(
            text(
                """
                INSERT INTO leases (
                  id, contributor_id, item_id, created_at, expires_at, submitted_at
                )
                SELECT
                  lpad(i::text, 36, 'l'),
                  '00000000-0000-0000-0000-000000000001',
                  lpad(i::text, 36, '0'),
                  NOW(),
                  NOW() + INTERVAL '30 minutes',
                  NOW()
                FROM generate_series(1, :submissions) AS s(i)
                """
            ),
            {"submissions": submissions},
        )
        conn.execute(
            text(
                """
                INSERT INTO submissions (
                  id, contributor_id, item_id, lease_id, model, quote, extraction,
                  bot_label, server_label, server_evidence, fingerprint,
                  in_confirmed_result, created_at, touched_at
                )
                SELECT
                  lpad(i::text, 36, 's'),
                  '00000000-0000-0000-0000-000000000001',
                  lpad(i::text, 36, '0'),
                  lpad(i::text, 36, 'l'),
                  CASE WHEN i % 2 = 0 THEN 'grok-3' ELSE 'gpt-5' END,
                  'quote',
                  '{"check":"grim"}'::jsonb,
                  'consistent',
                  'consistent',
                  '{}'::jsonb,
                  lpad(i::text, 64, 'a'),
                  false,
                  NOW(),
                  NOW()
                FROM generate_series(1, :submissions) AS s(i)
                """
            ),
            {"submissions": submissions},
        )
        conn.execute(text("ANALYZE papers"))
        conn.execute(text("ANALYZE items"))
        conn.execute(text("ANALYZE submissions"))
        conn.execute(text("ANALYZE leases"))
        counts = {
            "papers": conn.execute(text("SELECT count(*) FROM papers")).scalar(),
            "open_papers": conn.execute(
                text("SELECT count(*) FROM papers WHERE public IS TRUE AND confirmed_at IS NULL")
            ).scalar(),
            "items": conn.execute(text("SELECT count(*) FROM items")).scalar(),
            "submissions": conn.execute(text("SELECT count(*) FROM submissions")).scalar(),
        }
    counts["seed_seconds"] = round(time.perf_counter() - started, 3)
    return counts


def seed_heavy_frontier(engine, *, papers: int = 25) -> dict:
    """Mark the closest frontier papers as already submitted by each load worker."""
    with engine.begin() as conn:
        present = conn.execute(text("SELECT to_regclass('assignment_frontier_state')")).scalar()
        if not present:
            return {"papers": 0, "submissions": 0}
        generation = conn.execute(
            text("SELECT generation FROM assignment_frontier_state WHERE name = 'current'")
        ).scalar()
        item_ids = [
            row[0]
            for row in conn.execute(
                text(
                    """
                    SELECT item_id
                    FROM assignment_frontier_items
                    WHERE generation = :generation
                      AND paper_id IN (
                        SELECT paper_id
                        FROM assignment_frontier
                        WHERE generation = :generation
                        ORDER BY band, rank
                        LIMIT :papers
                      )
                    """
                ),
                {"generation": generation, "papers": papers},
            )
        ]
        workers = [
            row[0]
            for row in conn.execute(
                text(
                    """
                    SELECT id FROM contributors
                    WHERE github_login LIKE 'load-%' AND github_login <> 'load-seed'
                    """
                )
            )
        ]
        inserted = 0
        sequence = int(conn.execute(text("SELECT count(*) FROM submissions")).scalar() or 0)
        for contributor_id in workers:
            for item_id in item_ids:
                exists = conn.execute(
                    text(
                        """
                        SELECT 1 FROM submissions
                        WHERE contributor_id = :contributor_id
                          AND item_id = :item_id
                          AND voided_at IS NULL
                        """
                    ),
                    {"contributor_id": contributor_id, "item_id": item_id},
                ).scalar()
                if exists:
                    continue
                sequence += 1
                lease_id = f"h{sequence:035d}"
                submission_id = f"u{sequence:035d}"
                conn.execute(
                    text(
                        """
                        INSERT INTO leases (
                          id, contributor_id, item_id, created_at, expires_at, submitted_at
                        ) VALUES (
                          :lease_id, :contributor_id, :item_id, NOW(),
                          NOW() + interval '30 minutes', NOW()
                        )
                        """
                    ),
                    {
                        "lease_id": lease_id,
                        "contributor_id": contributor_id,
                        "item_id": item_id,
                    },
                )
                conn.execute(
                    text(
                        """
                        INSERT INTO submissions (
                          id, contributor_id, item_id, lease_id, model, quote, extraction,
                          bot_label, server_label, server_evidence, fingerprint,
                          in_confirmed_result, created_at, touched_at
                        ) VALUES (
                          :submission_id, :contributor_id, :item_id, :lease_id, 'grok-3',
                          'quote', '{"check":"grim"}'::jsonb, 'consistent', 'consistent',
                          '{}'::jsonb, :fingerprint, false, NOW(), NOW()
                        )
                        """
                    ),
                    {
                        "submission_id": submission_id,
                        "contributor_id": contributor_id,
                        "item_id": item_id,
                        "lease_id": lease_id,
                        "fingerprint": f"{sequence:064d}",
                    },
                )
                inserted += 1
        conn.execute(text("ANALYZE submissions"))
        conn.execute(text("ANALYZE leases"))
    return {"papers": papers, "items": len(item_ids), "workers": len(workers), "submissions": inserted}


def refresh_frontier_if_present(engine) -> dict | None:
    from publicpapers.config import Settings
    from publicpapers.db import make_session_factory

    inspector_sql = "SELECT to_regclass('assignment_frontier_state')"
    with engine.connect() as conn:
        present = conn.execute(text(inspector_sql)).scalar()
    if not present:
        return None
    from publicpapers.frontier import refresh_assignment_frontier

    factory = make_session_factory(engine)
    settings = Settings(database_url=str(engine.url))
    started = time.perf_counter()
    with factory() as session:
        result = refresh_assignment_frontier(session, settings)
        session.commit()
    result["refresh_seconds"] = round(time.perf_counter() - started, 3)
    return result


def _one_assignment(base_url: str, worker: int) -> tuple[float, int]:
    login = f"load-{worker}"
    request = Request(
        base_url.rstrip("/") + "/api/assignments",
        data=b"{}",
        method="POST",
        headers={
            "Authorization": f"Bearer dev:{login}",
            "X-Dev-Github-Created-At": "2018-01-01T00:00:00+00:00",
            "X-Dev-Github-Id": login,
            "Content-Type": "application/json",
        },
    )
    started = time.perf_counter()
    try:
        with urlopen(request, timeout=30) as response:
            body = json.loads(response.read().decode())
            lease_id = body.get("lease_id")
            status = response.status
    except HTTPError as exc:
        elapsed = time.perf_counter() - started
        return elapsed, int(exc.code)
    except URLError:
        elapsed = time.perf_counter() - started
        return elapsed, 0
    elapsed = time.perf_counter() - started
    if lease_id:
        release = Request(
            base_url.rstrip("/") + f"/api/assignments/{lease_id}/release",
            data=b'{"reason":"skip"}',
            method="POST",
            headers={
                "Authorization": f"Bearer dev:{login}",
                "X-Dev-Github-Created-At": "2018-01-01T00:00:00+00:00",
                "X-Dev-Github-Id": login,
                "Content-Type": "application/json",
            },
        )
        try:
            urlopen(release, timeout=30).read()
        except (HTTPError, URLError):
            pass
    return elapsed, status


def seed_findings(engine, *, papers: int = 400) -> dict:
    """Confirm a slice of papers so /api/findings/recent has flagged rows to page."""
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE papers
                SET confirmed_at = NOW() - interval '2 days'
                WHERE id IN (
                  SELECT id FROM papers
                  WHERE confirmed_at IS NULL
                  ORDER BY id
                  LIMIT :papers
                )
                """
            ),
            {"papers": papers},
        )
        conn.execute(
            text(
                """
                UPDATE items
                SET confirmed_at = NOW() - interval '1 day',
                    confirmed_label = CASE
                      WHEN kind = 'reference' THEN 'reference_unresolved'
                      ELSE 'inconsistent'
                    END,
                    confirmed_evidence = '{"check":"reported_mean"}'::jsonb
                WHERE paper_id IN (SELECT id FROM papers WHERE confirmed_at IS NOT NULL)
                  AND confirmed_at IS NULL
                  AND kind IN ('statistic', 'reference')
                """
            )
        )
        conn.execute(text("ANALYZE papers"))
        conn.execute(text("ANALYZE items"))
        flagged = conn.execute(
            text(
                """
                SELECT count(*) FROM items
                WHERE confirmed_label IN ('inconsistent', 'reference_unresolved')
                """
            )
        ).scalar()
    return {"confirmed_papers": papers, "flagged_items": int(flagged or 0)}


def _one_findings_page(base_url: str, page: int) -> tuple[float, int]:
    request = Request(
        base_url.rstrip("/")
        + f"/api/findings/recent?status=flagged&limit=50&page={page}",
        method="GET",
    )
    started = time.perf_counter()
    try:
        with urlopen(request, timeout=30) as response:
            response.read()
            status = response.status
    except HTTPError as exc:
        return time.perf_counter() - started, int(exc.code)
    except URLError:
        return time.perf_counter() - started, 0
    return time.perf_counter() - started, status


def run_findings_load(base_url: str, *, requests: int, concurrency: int) -> dict:
    latencies: list[float] = []
    statuses: dict[int, int] = {}
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [
            pool.submit(_one_findings_page, base_url, (index % 22) + 1)
            for index in range(requests)
        ]
        for future in as_completed(futures):
            elapsed, status = future.result()
            latencies.append(elapsed)
            statuses[status] = statuses.get(status, 0) + 1
    return {
        "requests": requests,
        "concurrency": concurrency,
        "wall_seconds": round(time.perf_counter() - started, 3),
        "p50_seconds": round(_percentile(latencies, 0.50), 3),
        "p95_seconds": round(_percentile(latencies, 0.95), 3),
        "statuses": statuses,
    }


def run_load(base_url: str, *, requests: int, concurrency: int, workers: int) -> dict:
    # Warm contributor rows so the timed loop is assignment work.
    for index in range(1, workers + 1):
        warm = Request(
            base_url.rstrip("/") + "/api/me",
            headers={
                "Authorization": f"Bearer dev:load-{index}",
                "X-Dev-Github-Created-At": "2018-01-01T00:00:00+00:00",
                "X-Dev-Github-Id": f"load-{index}",
            },
        )
        try:
            urlopen(warm, timeout=30).read()
        except (HTTPError, URLError):
            pass
    latencies: list[float] = []
    statuses: dict[int, int] = {}
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [
            pool.submit(_one_assignment, base_url, (index % workers) + 1)
            for index in range(requests)
        ]
        for future in as_completed(futures):
            elapsed, status = future.result()
            latencies.append(elapsed)
            statuses[status] = statuses.get(status, 0) + 1
    wall = time.perf_counter() - started
    return {
        "requests": requests,
        "concurrency": concurrency,
        "wall_seconds": round(wall, 3),
        "p50_seconds": round(_percentile(latencies, 0.50), 3),
        "p95_seconds": round(_percentile(latencies, 0.95), 3),
        "max_seconds": round(max(latencies) if latencies else 0.0, 3),
        "mean_seconds": round(statistics.fmean(latencies) if latencies else 0.0, 3),
        "statuses": statuses,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Load-test assignment requests")
    parser.add_argument("--database-url", default=os.environ.get("PUBLICPAPERS_DATABASE_URL", ""))
    parser.add_argument("--base-url", default="")
    parser.add_argument("--seed", action="store_true")
    parser.add_argument("--seed-findings", action="store_true")
    parser.add_argument("--seed-heavy-frontier", action="store_true")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--findings-requests", type=int, default=0)
    parser.add_argument("--findings-concurrency", type=int, default=10)
    parser.add_argument("--papers", type=int, default=DEFAULT_PAPERS)
    parser.add_argument("--items", type=int, default=DEFAULT_ITEMS)
    parser.add_argument("--submissions", type=int, default=DEFAULT_SUBMISSIONS)
    parser.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    parser.add_argument("--requests", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--label", default="assignments")
    args = parser.parse_args(argv)
    report: dict = {"label": args.label}
    engine = None
    if args.database_url:
        engine = create_engine(args.database_url)
    if args.seed:
        if engine is None:
            raise SystemExit("--seed needs --database-url or PUBLICPAPERS_DATABASE_URL")
        report["seed"] = seed_database(
            engine,
            papers=args.papers,
            items=args.items,
            submissions=args.submissions,
            workers=args.workers,
        )
    if args.seed_findings:
        if engine is None:
            raise SystemExit("--seed-findings needs --database-url or PUBLICPAPERS_DATABASE_URL")
        report["findings_seed"] = seed_findings(engine)
    if args.refresh:
        if engine is None:
            raise SystemExit("--refresh needs --database-url or PUBLICPAPERS_DATABASE_URL")
        report["refresh"] = refresh_frontier_if_present(engine)
    if args.seed_heavy_frontier:
        if engine is None:
            raise SystemExit("--seed-heavy-frontier needs --database-url or PUBLICPAPERS_DATABASE_URL")
        report["heavy_frontier"] = seed_heavy_frontier(engine)
    if args.base_url:
        report["load"] = run_load(
            args.base_url,
            requests=args.requests,
            concurrency=args.concurrency,
            workers=args.workers,
        )
        if args.findings_requests:
            report["findings"] = run_findings_load(
                args.base_url,
                requests=args.findings_requests,
                concurrency=args.findings_concurrency,
            )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
