"""Reclassify must not keep one transaction open for the whole table."""

from publicpapers.jobs.papers import _batch_hook, _batch_size, reclassify_stored
from publicpapers.models import CorpusPaper
from publicpapers.service import new_id, utcnow


def test_reclassify_commits_in_batches(client):
    session = client.app.state.Session()
    try:
        for index in range(5):
            session.add(
                CorpusPaper(
                    id=new_id(),
                    doi=f"10.9/batch-{index}",
                    title="A stored row",
                    year=2020,
                    field="medicine",
                    source="europepmc",
                    source_url=f"https://example.test/batch-{index}",
                    sample_key=index + 1,
                    created_at=utcnow(),
                    updated_at=utcnow(),
                )
            )
        session.commit()
        commits = {"n": 0}
        real = session.commit

        def counted(*args, **kwargs):
            commits["n"] += 1
            return real(*args, **kwargs)

        session.commit = counted
        size_token = _batch_size.set(2)
        hook_token = _batch_hook.set(session.commit)
        try:
            reclassify_stored(session, {})
        finally:
            _batch_hook.reset(hook_token)
            _batch_size.reset(size_token)
        assert commits["n"] >= 2
    finally:
        session.close()
