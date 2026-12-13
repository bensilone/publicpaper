"""Recompute every item. Safe to rerun after a threshold change."""

from __future__ import annotations

from publicpapers.config import get_settings
from publicpapers.db import init_db, make_engine, make_session_factory
from publicpapers.service import ensure_hidden_tests, recompute_all
from publicpapers.storage import build_storage


def main() -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    init_db(engine)
    factory = make_session_factory(engine)
    storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
    with factory() as session:
        ensure_hidden_tests(session, storage)
        count = recompute_all(session, storage, settings)
        from publicpapers.suggestions import resolve_open_suggestions

        resolved = resolve_open_suggestions(session, settings)
        session.commit()
    print(f"recomputed {count} items")
    print(f"resolved {resolved} metadata suggestions")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
