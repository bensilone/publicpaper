"""Process entrypoint. `serve` runs the API; `intake` and `consensus` are jobs.

`submissions recheck` re-grounds stored submissions. Web startup does not.
`submissions recheck-reference-notes --dry-run` lists confirmed reference
flags that would change under the note rules.
`submissions truncation-replay --database-url URL` reports confirmed items
that would become consistent under a truncation tolerance. It writes nothing.
`submissions withdraw-replay --database-url URL` estimates confirmation and
flag changes for operator voids and recent withdrawal requests. It writes nothing.
`maintenance run` repairs credits, open questions, and code units.
"""

from __future__ import annotations

import os
import sys


def main(argv: list[str] | None = None) -> None:
    from publicpapers.logsetup import configure_logging

    configure_logging()
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else "serve"
    if command == "serve":
        import uvicorn

        from publicpapers.config import get_settings

        settings = get_settings()
        uvicorn.run(
            "publicpapers.main:app",
            host="0.0.0.0",
            port=int(os.environ.get("PORT", "8000")),
            factory=False,
        )
        return
    if command == "intake":
        from publicpapers.jobs.intake import main as intake_main

        raise SystemExit(intake_main(args[1:]))
    if command == "consensus":
        from publicpapers.jobs.consensus import main as consensus_main

        raise SystemExit(consensus_main(args[1:]))
    if command == "corpus":
        from publicpapers.jobs.corpus import main as corpus_main

        raise SystemExit(corpus_main(args[1:]))
    if command == "items":
        from publicpapers.jobs.items import main as items_main

        raise SystemExit(items_main(args[1:]))
    if command == "submissions":
        from publicpapers.jobs.submissions import main as submissions_main

        raise SystemExit(submissions_main(args[1:]))
    if command == "papers":
        from publicpapers.jobs.papers import main as papers_main

        raise SystemExit(papers_main(args[1:]))
    if command == "leases":
        from publicpapers.jobs.leases import main as leases_main

        raise SystemExit(leases_main(args[1:]))
    if command == "metadata":
        from publicpapers.jobs.metadata import main as metadata_main

        raise SystemExit(metadata_main(args[1:]))
    if command == "citations":
        from publicpapers.jobs.citations import main as citations_main

        raise SystemExit(citations_main(args[1:]))
    if command == "contributors":
        from publicpapers.jobs.contributors import main as contributors_main

        raise SystemExit(contributors_main(args[1:]))
    if command == "tokens":
        from publicpapers.jobs.tokens import main as tokens_main

        raise SystemExit(tokens_main(args[1:]))
    if command == "maintenance":
        from publicpapers.jobs.maintenance import main as maintenance_main

        raise SystemExit(maintenance_main(args[1:]))
    if command == "calibration":
        from publicpapers.jobs.calibration import main as calibration_main

        raise SystemExit(calibration_main(args[1:]))
    if command == "quality":
        from publicpapers.jobs.quality import main as quality_main

        raise SystemExit(quality_main(args[1:]))
    if command == "uptime":
        from publicpapers.jobs.uptime import main as uptime_main

        raise SystemExit(uptime_main(args[1:]))
    if command == "frontier":
        from publicpapers.jobs.frontier import main as frontier_main

        raise SystemExit(frontier_main(args[1:]))
    raise SystemExit(f"unknown command {command}")


if __name__ == "__main__":
    main()
