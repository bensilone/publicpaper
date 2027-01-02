"""Pull explorer fields from OpenAlex, Crossref, and JATS."""

from __future__ import annotations

import xml.etree.ElementTree as ET

from publicpapers.corpus.license import classify_license
from publicpapers.explorer.ids import country_code, name_key, short_openalex
from publicpapers.intake.jats import local, norm_ws


def _text(value: object, limit: int) -> str:
    return str(value or "").strip()[:limit]


def license_code_for(raw: str | None) -> str:
    if not raw:
        return ""
    return classify_license(raw, source_open=False).code


def extract_openalex(work: dict) -> dict:
    """Bibliographic graph for one OpenAlex work. Missing keys stay empty."""
    topics = []
    primary = work.get("primary_topic") if isinstance(work.get("primary_topic"), dict) else None
    raw_topics = work.get("topics") if isinstance(work.get("topics"), list) else []
    seen_topics: set[str] = set()
    for index, topic in enumerate(([primary] if primary else []) + list(raw_topics)):
        if not isinstance(topic, dict):
            continue
        topic_id = short_openalex(topic.get("id"))
        if not topic_id or topic_id in seen_topics:
            continue
        seen_topics.add(topic_id)
        field = topic.get("field") if isinstance(topic.get("field"), dict) else {}
        subfield = topic.get("subfield") if isinstance(topic.get("subfield"), dict) else {}
        domain = topic.get("domain") if isinstance(topic.get("domain"), dict) else {}
        score = topic.get("score")
        try:
            score_n = float(score) if score is not None else None
        except (TypeError, ValueError):
            score_n = None
        topics.append(
            {
                "id": topic_id,
                "display_name": _text(topic.get("display_name"), 200),
                "field_id": _text(field.get("id"), 16).rsplit("/", 1)[-1],
                "field_name": _text(field.get("display_name"), 80),
                "subfield_id": _text(subfield.get("id"), 16).rsplit("/", 1)[-1],
                "subfield_name": _text(subfield.get("display_name"), 160),
                "domain_id": _text(domain.get("id"), 16).rsplit("/", 1)[-1],
                "domain_name": _text(domain.get("display_name"), 80),
                "score": score_n,
                "is_primary": index == 0,
            }
        )

    institutions = []
    countries: set[str] = set()
    authors = []
    seen_inst: set[str] = set()
    seen_authors: set[str] = set()
    authorships = work.get("authorships") if isinstance(work.get("authorships"), list) else []
    for position, authorship in enumerate(authorships[:100]):
        if not isinstance(authorship, dict):
            continue
        author = authorship.get("author") if isinstance(authorship.get("author"), dict) else {}
        author_id = short_openalex(author.get("id"))
        if author_id and author_id not in seen_authors:
            seen_authors.add(author_id)
            authors.append(
                {
                    "id": author_id,
                    "display_name": _text(author.get("display_name"), 300),
                    "orcid": _text(author.get("orcid"), 32).rsplit("/", 1)[-1],
                    "position": position,
                }
            )
        for country in authorship.get("countries") or []:
            code = country_code(country)
            if code:
                countries.add(code)
        for inst in authorship.get("institutions") or []:
            if not isinstance(inst, dict):
                continue
            inst_id = short_openalex(inst.get("id"))
            code = country_code(inst.get("country_code"))
            if code:
                countries.add(code)
            if not inst_id or inst_id in seen_inst:
                continue
            seen_inst.add(inst_id)
            institutions.append(
                {
                    "id": inst_id,
                    "ror": _text(inst.get("ror"), 64),
                    "display_name": _text(inst.get("display_name"), 300),
                    "country_code": code,
                }
            )

    funders = []
    seen_funders: set[str] = set()
    for funder in work.get("funders") or []:
        if not isinstance(funder, dict):
            continue
        funder_id = short_openalex(funder.get("id"))
        if not funder_id or funder_id in seen_funders:
            continue
        seen_funders.add(funder_id)
        funders.append(
            {
                "id": funder_id,
                "openalex_id": funder_id,
                "ror": _text(funder.get("ror"), 64),
                "display_name": _text(funder.get("display_name"), 300),
                "crossref_doi": "",
                "source": "openalex",
            }
        )

    grants = []
    awards = work.get("awards") if isinstance(work.get("awards"), list) else []
    # Older snapshots still used grants. Read them only when awards is empty.
    if not awards and isinstance(work.get("grants"), list):
        awards = work.get("grants") or []
    for award in awards:
        if not isinstance(award, dict):
            continue
        raw = award.get("funder_award_id") or award.get("award_id") or award.get("id") or ""
        funder_openalex = short_openalex(award.get("funder_id") or award.get("funder"))
        funder_name = _text(award.get("funder_display_name"), 300)
        if not str(raw).strip():
            continue
        grants.append(
            {
                "raw": _text(raw, 160),
                "funder_id": funder_openalex,
                "funder_name": funder_name,
                "source": "openalex",
            }
        )
        if funder_openalex and funder_openalex not in seen_funders:
            seen_funders.add(funder_openalex)
            funders.append(
                {
                    "id": funder_openalex,
                    "openalex_id": funder_openalex,
                    "ror": "",
                    "display_name": funder_name,
                    "crossref_doi": "",
                    "source": "openalex",
                }
            )

    location = work.get("primary_location") if isinstance(work.get("primary_location"), dict) else {}
    source = location.get("source") if isinstance(location.get("source"), dict) else {}
    journal_id = short_openalex(source.get("id"))
    issn = _text(source.get("issn_l"), 16)
    journal_name = _text(source.get("display_name"), 300)
    publisher = _text(source.get("host_organization_name"), 300)
    license_raw = _text(location.get("license") or work.get("license"), 200)
    open_access = work.get("open_access") if isinstance(work.get("open_access"), dict) else {}
    year = work.get("publication_year")
    try:
        year_n = int(year) if year is not None else None
    except (TypeError, ValueError):
        year_n = None
    cited = work.get("cited_by_count")
    try:
        cited_n = int(cited) if cited is not None else None
    except (TypeError, ValueError):
        cited_n = None
    return {
        "openalex_id": short_openalex(work.get("id")),
        "title": _text(work.get("display_name") or work.get("title"), 2000),
        "year": year_n,
        "cited_by_count": cited_n,
        "retracted": bool(work.get("is_retracted")),
        "topics": topics,
        "institutions": institutions,
        "countries": sorted(countries),
        "authors": authors,
        "funders": funders,
        "grants": grants,
        "journal": {
            "id": journal_id or (("issn:" + issn) if issn else ""),
            "openalex_id": journal_id,
            "issn": issn,
            "display_name": journal_name,
            "publisher": publisher,
        },
        "publisher": publisher,
        "oa_status": _text(open_access.get("oa_status"), 16),
        "is_oa": bool(open_access.get("is_oa")),
        "license": license_raw,
        "license_code": license_code_for(license_raw),
    }


def extract_crossref_funding(message: dict) -> dict:
    funders = []
    grants = []
    for funder in message.get("funder") or []:
        if not isinstance(funder, dict):
            continue
        name = _text(funder.get("name"), 300)
        doi = _text(funder.get("DOI") or funder.get("doi"), 255)
        if doi.lower().startswith("https://doi.org/"):
            doi = doi[16:]
        if not name and not doi:
            continue
        funders.append(
            {
                "id": "",
                "openalex_id": "",
                "ror": "",
                "display_name": name,
                "crossref_doi": doi.lower(),
                "source": "crossref",
            }
        )
        awards = funder.get("award") or []
        if isinstance(awards, str):
            awards = [awards]
        for award in awards:
            raw = _text(award, 160)
            if raw:
                grants.append(
                    {
                        "raw": raw,
                        "funder_id": "",
                        "funder_name": name,
                        "funder_doi": doi.lower(),
                        "source": "crossref",
                    }
                )
    return {"funders": funders, "grants": grants}


def extract_jats_funding(xml: bytes | str) -> dict:
    """Read funding-group / award-id from stored JATS. Does not return full text."""
    if not xml:
        return {"funders": [], "grants": []}
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return {"funders": [], "grants": []}
    funders = []
    grants = []
    seen: set[tuple[str, str]] = set()
    for node in root.iter():
        if local(node.tag) not in {"funding-group", "award-group", "funding-source"}:
            continue
        if local(node.tag) == "funding-source" and node is not root:
            # Handled with the parent award-group when present.
            continue
        sources = []
        awards = []
        for child in node.iter():
            tag = local(child.tag)
            if tag in {"funding-source", "institution"}:
                text = norm_ws("".join(child.itertext()))
                if text:
                    sources.append(text)
            elif tag == "award-id":
                text = norm_ws("".join(child.itertext()))
                if text:
                    awards.append(text)
        if local(node.tag) == "funding-group" and any(
            local(child.tag) == "award-group" for child in list(node)
        ):
            continue
        name = sources[0] if sources else ""
        if name:
            funders.append(
                {
                    "id": "",
                    "openalex_id": "",
                    "ror": "",
                    "display_name": name[:300],
                    "crossref_doi": "",
                    "source": "jats",
                }
            )
        for raw in awards:
            key = (name_key(name), raw)
            if key in seen:
                continue
            seen.add(key)
            grants.append(
                {
                    "raw": raw[:160],
                    "funder_id": "",
                    "funder_name": name[:300],
                    "source": "jats",
                }
            )
    # Also catch award-id nodes that sit outside award-group.
    if not grants:
        for node in root.iter():
            if local(node.tag) != "award-id":
                continue
            raw = norm_ws("".join(node.itertext()))
            if raw:
                grants.append({"raw": raw[:160], "funder_id": "", "funder_name": "", "source": "jats"})
    return {"funders": funders, "grants": grants}
