"""Pull a batch of PMC Open Access papers. Identifiers only; the job fetches."""

from __future__ import annotations

import argparse
import time

import httpx

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.intake.fetch import NotOpenAccess, UpstreamError, fetch_pmc_xml, openalex_work, search_oa_pmcids
from publicpapers.intake.pipeline import VersionFixed, ingest_xml
from publicpapers.service import ensure_hidden_tests, private_log
from publicpapers.storage import build_storage


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest PMC Open Access papers")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--pmcid", action="append", default=[])
    args = parser.parse_args(argv)
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    stored = 0
    with factory() as session:
        ensure_hidden_tests(session, storage, settings)
        session.commit()
    with httpx.Client(timeout=20.0) as client:
        pmcids = [item.upper() for item in args.pmcid]
        if len(pmcids) < args.limit:
            pmcids.extend(
                search_oa_pmcids(client, limit=args.limit, contact=settings.contact_email)
            )
        seen: set[str] = set()
        for pmcid in pmcids:
            if pmcid in seen or stored >= args.limit:
                continue
            seen.add(pmcid)
            try:
                xml = fetch_pmc_xml(client, pmcid, contact=settings.contact_email)
                from publicpapers.intake.jats import parse_jats

                parsed = parse_jats(xml)
                openalex = None
                if parsed.doi:
                    try:
                        openalex = openalex_work(client, parsed.doi, contact=settings.contact_email)
                    except UpstreamError:
                        openalex = None
                with factory() as session:
                    paper = ingest_xml(session, storage, pmcid=pmcid, xml=xml, openalex=openalex)
                    private_log(
                        session,
                        storage,
                        kind="intake",
                        paper_id=paper.id,
                        payload={"pmcid": paper.pmcid, "doi": paper.doi, "content_hash": paper.content_hash},
                    )
                    session.commit()
                    print(f"ingested {paper.pmcid} {paper.doi or ''} {paper.content_hash}", flush=True)
                stored += 1
            except (NotOpenAccess, VersionFixed, ValueError, UpstreamError) as exc:
                print(f"skipped {pmcid}: {exc.__class__.__name__}", flush=True)
            time.sleep(0.25)
    print(f"stored {stored}")
    return 0 if stored else 1


if __name__ == "__main__":
    raise SystemExit(main())
