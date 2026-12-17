"""Download the OpenAlex topic list and write a name-to-field map.

Uses the unauthenticated polite pool (a mailto, no API key). That pool is
separate from the keyed daily budget. Run it when the polite pool has room:

  python scripts/fetch_openalex_topics.py

The output is publicpapers/openalex_topics.json. Reclassify reads that
file. It does not call /topics at runtime.
"""

from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_OUT = _ROOT / "publicpapers" / "openalex_topics.json"
_MAILTO = "contact@publicpaper.org"
_PAGE = 200


def _get(page: int) -> dict:
    query = urllib.parse.urlencode(
        {
            "per-page": str(_PAGE),
            "page": str(page),
            "select": "id,display_name,subfield,field,domain",
            "mailto": _MAILTO,
        }
    )
    request = urllib.request.Request(
        "https://api.openalex.org/topics?" + query,
        headers={"User-Agent": f"publicpapers (mailto:{_MAILTO})"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def main() -> int:
    rows: list[dict] = []
    page = 1
    total = None
    while True:
        payload = _get(page)
        batch = payload.get("results") or []
        if total is None:
            total = (payload.get("meta") or {}).get("count")
        rows.extend(row for row in batch if isinstance(row, dict))
        print(f"page {page} rows {len(rows)} of {total}", flush=True)
        if not batch or (total is not None and len(rows) >= int(total)):
            break
        page += 1
        time.sleep(0.2)
    by_name: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        name = str(row.get("display_name") or "").strip().casefold()
        field = row.get("field") if isinstance(row.get("field"), dict) else {}
        field_id = str(field.get("id") or "").rstrip("/").split("/")[-1]
        if name and field_id.isdigit():
            by_name[name].add(field_id)
    topics = {name: next(iter(ids)) for name, ids in sorted(by_name.items()) if len(ids) == 1}
    omitted = sorted(name for name, ids in by_name.items() if len(ids) > 1)
    body = {
        "source": "https://api.openalex.org/topics",
        "mailto": _MAILTO,
        "count": len(topics),
        "ambiguous_omitted": omitted,
        "topics": topics,
    }
    _OUT.parent.mkdir(parents=True, exist_ok=True)
    _OUT.write_text(json.dumps(body, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {_OUT} topics={len(topics)} ambiguous={len(omitted)}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
