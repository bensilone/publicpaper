"""In-memory corpus record, before it is a database row."""

from __future__ import annotations

from dataclasses import dataclass, field

# A question passage, not the article. Longer text stays in object storage.
ABSTRACT_CAP = 3000


def cap_abstract(text: str | None) -> str | None:
    """Plain abstract text, capped so a corpus row cannot store a full paper."""
    from publicpapers.textrepair import repair_text

    cleaned = " ".join(repair_text(text or "").split())
    if not cleaned:
        return None
    return cleaned[:ABSTRACT_CAP]


@dataclass
class CorpusDraft:
    pmcid: str | None
    pmid: str | None
    doi: str | None
    title: str
    journal: str | None
    year: int | None
    field: str
    subject: str | None
    license_raw: str | None
    license_code: str
    redistributable: bool
    source: str
    source_url: str
    xml_url: str | None
    xml: bytes | None = None
    manifest: list[dict] = field(default_factory=list)
    has_tables: bool = False
    has_supplementary: bool = False
    has_statistics: bool = False
    n_refs: int = 0
    retracted: bool = False
    openalex_id: str | None = None
    topic_field_id: str | None = None
    topic_subfield_id: str | None = None
    topic_field: str | None = None
    topic_subfield: str | None = None
    cited_by_count: int | None = None
    enrichment_pending: bool = False
    abstract: str | None = None
    trans_title: str | None = None

    @property
    def rich(self) -> bool:
        return self.has_tables or self.has_statistics

    @property
    def checkable(self) -> bool:
        return self.rich or self.has_supplementary or self.n_refs > 0

    @property
    def priority(self) -> int:
        score = 0
        if self.has_tables:
            score += 4
        if self.has_statistics:
            score += 4
        if self.has_supplementary:
            score += 2
        if self.n_refs > 0:
            score += 1
        return score

    @property
    def identity_ok(self) -> bool:
        return bool(self.doi or self.pmcid or self.pmid)
