"""Ingest about 20 PMC Open Access papers.

Usage, from the repository root, against the compose database:

  docker compose run --rm api intake --limit 20
  python scripts/seed_pmc.py --limit 20
"""

from publicpapers.jobs.intake import main

if __name__ == "__main__":
    raise SystemExit(main())
