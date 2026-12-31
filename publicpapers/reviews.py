"""Layer 2 full-paper review.

These reviews sit beside Layer 1 item checks. They do not change Layer 1
weights, hidden-test accuracy, cluster protections, or confirmation
thresholds. Live reviews on public studies add leaderboard points.
A public consensus appears only after enough independent
reviews from distinct model families. Quotes must appear in the stored
paper text.
"""

from __future__ import annotations

import random
import re
import unicodedata
from collections import Counter
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from publicpapers.article import readable_review_article
from publicpapers.config import Settings
from publicpapers.context import snapshot_bytes
from publicpapers.corpus.license import classify_license
from publicpapers.model_family import MODEL_FAMILY_LABELS, normalize_model_family
from publicpapers.models import Contributor, CorpusPaper, Paper, PaperReview, Submission
from publicpapers.storage import Storage
from publicpapers.textrepair import repair_utf8_mojibake_runs

STUDY_DESIGNS = (
    "rct",
    "observational",
    "meta_analysis",
    "in_vitro",
    "computational",
    "case_study",
    "review",
    "other",
)
CLAIMS_MATCH = ("supported", "mostly_supported", "overstated")
EVIDENCE_STRENGTH = ("strong", "moderate", "preliminary", "inconclusive")
LIMITATION_CATEGORIES = (
    "sample_size",
    "methodology",
    "confounders",
    "generalizability",
    "missing_data",
    "overclaiming",
    "other",
)
REDISTRIBUTABLE_CODES = {"cc-by", "cc-by-sa", "cc0"}

MIN_QUOTE_CHARS = 20
MAX_QUOTE_CHARS = 500
MAX_CLAIM_CHARS = 500
MAX_NOTE_CHARS = 400
MAX_QUESTION_CHARS = 400
MAX_CONCEPT_CHARS = 40
MIN_CONCEPT_CHARS = 2
MAX_MODEL_CHARS = 200
ASSIGNMENT_POOL = 48

_QUOTE_MAP = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u2032": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
        "\u2033": '"',
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
        "\u2212": "-",
        "\u00a0": " ",
        "\u202f": " ",
        "\u2009": " ",
        "\ufb00": "ff",
        "\ufb01": "fi",
        "\ufb02": "fl",
        "\ufb03": "ffi",
        "\ufb04": "ffl",
    }
)


class ClaimIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim: str = Field(min_length=8, max_length=MAX_CLAIM_CHARS)
    quote: str = Field(min_length=MIN_QUOTE_CHARS, max_length=MAX_QUOTE_CHARS)


class LimitationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: str
    note: str = Field(min_length=8, max_length=MAX_NOTE_CHARS)
    quote: str = Field(min_length=MIN_QUOTE_CHARS, max_length=MAX_QUOTE_CHARS)

    @field_validator("category")
    @classmethod
    def _category(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if cleaned not in LIMITATION_CATEGORIES:
            raise ValueError("category is not allowed")
        return cleaned


class QuestionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=8, max_length=MAX_QUESTION_CHARS)
    quote: str = Field(min_length=MIN_QUOTE_CHARS, max_length=MAX_QUOTE_CHARS)


class ReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=())
    paper_id: str
    model: str
    study_design: str
    claims_match_results: str
    evidence_strength: str
    data_available: bool
    code_available: bool
    preregistered: bool
    conflicts_disclosed: bool
    sample_size_summary: str = Field(max_length=200)
    core_claims: list[ClaimIn] = Field(min_length=1, max_length=3)
    key_limitations: list[LimitationIn] = Field(min_length=1, max_length=3)
    open_questions: list[QuestionIn] = Field(min_length=1, max_length=2)
    key_concepts: list[str] = Field(min_length=3, max_length=12)

    @field_validator("study_design")
    @classmethod
    def _study_design(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if cleaned not in STUDY_DESIGNS:
            raise ValueError("study_design is not allowed")
        return cleaned

    @field_validator("claims_match_results")
    @classmethod
    def _claims_match(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if cleaned not in CLAIMS_MATCH:
            raise ValueError("claims_match_results is not allowed")
        return cleaned

    @field_validator("evidence_strength")
    @classmethod
    def _evidence(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if cleaned not in EVIDENCE_STRENGTH:
            raise ValueError("evidence_strength is not allowed")
        return cleaned

    @field_validator("paper_id", "model", "sample_size_summary")
    @classmethod
    def _strip(cls, value: str) -> str:
        return (value or "").strip()


def account_age_weight(
    github_created_at: datetime,
    now: datetime,
    *,
    test_correct: int = 0,
    test_total: int = 0,
) -> float:
    """Same age schedule Layer 1 uses. Layer 2 only reads it."""
    from publicpapers.scoring import account_age_factor

    return account_age_factor(
        github_created_at,
        now,
        test_correct=test_correct,
        test_total=test_total,
    )


def layer1_submission_count(session: Session, contributor_id: str) -> int:
    return int(
        session.scalar(
            select(func.count())
            .select_from(Submission)
            .where(
                Submission.contributor_id == contributor_id,
                Submission.voided_at.is_(None),
            )
        )
        or 0
    )


def trust_gate_reason(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
) -> str | None:
    """None when the account may take Layer 2 work. Otherwise a short reason."""
    from publicpapers.identity import account_created_at

    age_weight = account_age_weight(
        account_created_at(contributor),
        now,
        test_correct=int(contributor.test_correct or 0),
        test_total=int(contributor.test_total or 0),
    )
    if age_weight + 1e-12 < float(settings.review_min_age_weight):
        return "account_age"
    if layer1_submission_count(session, contributor.id) < int(settings.review_min_submissions):
        return "layer1_submissions"
    scored = int(contributor.test_total or 0)
    if scored >= int(settings.review_min_hidden_tests):
        correct = int(contributor.test_correct or 0)
        accuracy = (correct / scored) if scored else 0.0
        if accuracy + 1e-12 < float(settings.review_min_accuracy):
            return "hidden_test_accuracy"
    return None


def contributor_passes_trust_gate(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
) -> bool:
    return trust_gate_reason(session, contributor, settings, now) is None


def repair_classic_mojibake(value: str) -> str:
    """Repair classic UTF-8-as-Latin-1 or cp1252 sequences.

    Valid Unicode such as Müller, β, and μg is left unchanged. A second
    pass catches a doubled decode and then stops.
    """
    text = value or ""
    for _ in range(2):
        fixed = repair_utf8_mojibake_runs(text)
        if fixed == text:
            break
        text = fixed
    return text


def normalize_quote_text(value: str) -> str:
    """Collapse whitespace and fold quotes, dashes, ligatures, and case."""
    text = unicodedata.normalize("NFKC", repair_classic_mojibake(value or ""))
    text = text.translate(_QUOTE_MAP)
    text = re.sub(r"\s+", " ", text).strip()
    return text.casefold()


def _flatten_article(article: dict | None) -> str:
    if not article:
        return ""
    parts: list[str] = []
    abstract = (article.get("abstract") or "").strip()
    if abstract:
        parts.append(abstract)

    def walk(sections: list) -> None:
        for section in sections or []:
            heading = (section.get("heading") or "").strip()
            if heading:
                parts.append(heading)
            for block in section.get("blocks") or []:
                kind = block.get("kind")
                if kind == "p" and block.get("text"):
                    parts.append(str(block["text"]))
                elif kind == "list":
                    parts.extend(str(entry) for entry in (block.get("entries") or []) if entry)
                elif kind == "table":
                    table_text = str(block.get("text") or "").strip()
                    if table_text:
                        parts.append(table_text)
                    else:
                        if block.get("caption"):
                            parts.append(str(block["caption"]))
                        headers = block.get("headers") or []
                        if headers:
                            parts.append(" | ".join(str(cell) for cell in headers))
                        for row in block.get("rows") or []:
                            parts.append(" | ".join(str(cell) for cell in row))
            walk(section.get("sections") or [])

    walk(article.get("sections") or [])
    return "\n".join(part for part in parts if part)


def paper_plain_text(storage: Storage | None, paper: Paper) -> str:
    raw = snapshot_bytes(storage, paper)
    if not raw:
        return ""
    article = readable_review_article(raw)
    body = _flatten_article(article)
    if body:
        return repair_classic_mojibake(body)
    try:
        return repair_classic_mojibake(raw.decode("utf-8", "replace"))
    except Exception:
        return ""


def review_abstract(storage: Storage | None, paper: Paper) -> str:
    """Prefer the JATS abstract, then a repaired stored abstract."""
    raw = snapshot_bytes(storage, paper)
    article = readable_review_article(raw) if raw else None
    jats_abstract = repair_classic_mojibake(((article or {}).get("abstract") or "").strip())
    if jats_abstract:
        return jats_abstract
    return repair_classic_mojibake((paper.abstract_text or "").strip())


def capped_review_full_text(storage: Storage | None, paper: Paper, settings: Settings | None = None) -> tuple[str, bool]:
    """The Layer 2 full_text payload, and whether it was cut at the character cap."""
    settings = _review_settings(settings)
    cap = max(1000, int(settings.review_full_text_chars or 250000))
    full_text = paper_plain_text(storage, paper)
    truncated = len(full_text) > cap
    if truncated:
        full_text = full_text[:cap]
    return full_text, truncated


def paper_search_text(
    storage: Storage | None,
    paper: Paper,
    settings: Settings | None = None,
) -> str:
    full_text, _truncated = capped_review_full_text(storage, paper, settings)
    chunks = [
        repair_classic_mojibake(paper.title or ""),
        repair_classic_mojibake(paper.trans_title or ""),
        review_abstract(storage, paper),
        full_text,
    ]
    return "\n".join(chunk for chunk in chunks if chunk)


def extract_review_searchable_text(
    storage: Storage | None,
    paper: Paper,
    settings: Settings | None = None,
) -> str:
    """Same paper text Layer 2 quote checks use, including cleaned abstract and back matter."""
    return paper_search_text(storage, paper, settings)


def paper_has_full_text(storage: Storage | None, paper: Paper) -> bool:
    return bool(paper_plain_text(storage, paper).strip())


def paper_license_redistributable(session: Session, paper: Paper) -> bool:
    decision = classify_license(paper.license, source_open=True)
    if decision.code in REDISTRIBUTABLE_CODES and decision.redistributable:
        return True
    clauses = [CorpusPaper.paper_id == paper.id]
    if paper.doi:
        clauses.append(CorpusPaper.doi == paper.doi)
    if paper.pmcid:
        clauses.append(CorpusPaper.pmcid == paper.pmcid)
    row = session.execute(
        select(CorpusPaper.redistributable, CorpusPaper.license_code, CorpusPaper.license)
        .where(or_(*clauses))
        .limit(1)
    ).first()
    if row is None:
        return False
    redistributable, license_code, license_raw = row
    if redistributable:
        return True
    if (license_code or "") in REDISTRIBUTABLE_CODES:
        return True
    fallback = classify_license(license_raw, source_open=True)
    return fallback.code in REDISTRIBUTABLE_CODES and fallback.redistributable


def paper_is_review_eligible(
    session: Session,
    storage: Storage | None,
    paper: Paper | None,
    *,
    contributor_id: str | None = None,
) -> bool:
    from publicpapers.service import _public_confirmed_paper_filter

    if paper is None:
        return False
    if paper.retracted:
        return False
    matched = session.scalar(
        select(Paper.id).where(Paper.id == paper.id, *_public_confirmed_paper_filter())
    )
    if matched is None:
        return False
    if not paper_license_redistributable(session, paper):
        return False
    if not paper_has_full_text(storage, paper):
        return False
    if contributor_id and live_review_for(session, paper.id, contributor_id) is not None:
        return False
    return True


def live_review_for(session: Session, paper_id: str, contributor_id: str) -> PaperReview | None:
    return session.scalar(
        select(PaperReview).where(
            PaperReview.paper_id == paper_id,
            PaperReview.contributor_id == contributor_id,
            PaperReview.voided_at.is_(None),
        )
    )


def live_reviews_for_paper(session: Session, paper_id: str) -> list[PaperReview]:
    return list(
        session.scalars(
            select(PaperReview)
            .where(PaperReview.paper_id == paper_id, PaperReview.voided_at.is_(None))
            .order_by(PaperReview.created_at, PaperReview.id)
        )
    )


def counted_model_families(reviews: list[PaperReview]) -> set[str]:
    families: set[str] = set()
    for review in reviews:
        family = normalize_model_family(review.model_family or review.model)[0]
        if family != "unspecified":
            families.add(family)
    return families


def _review_settings(settings: Settings | None) -> Settings:
    return settings if settings is not None else Settings()


def review_consensus_reached(reviews: list[PaperReview], settings: Settings | None = None) -> bool:
    settings = _review_settings(settings)
    if len(reviews) < int(settings.review_min_count):
        return False
    return len(counted_model_families(reviews)) >= int(settings.review_min_model_families)


def _review_schema_instructions() -> dict:
    return {
        "study_design": list(STUDY_DESIGNS),
        "claims_match_results": list(CLAIMS_MATCH),
        "evidence_strength": list(EVIDENCE_STRENGTH),
        "limitation_categories": list(LIMITATION_CATEGORIES),
        "core_claims": "1 to 3 objects with claim and quote",
        "key_limitations": "1 to 3 objects with category, note, and quote",
        "open_questions": "1 to 2 objects with question and quote",
        "key_concepts": "3 to 6 short tags",
        "quote_rule": (
            "Every quote must be 20 to 500 characters and appear verbatim in "
            "the paper title, abstract, or full_text after whitespace and punctuation folding."
        ),
        "claim_chars": "8 to 500",
        "limitation_note_chars": "8 to 400",
        "question_chars": "8 to 400",
        "quote_chars": "20 to 500",
        "key_concept_chars": "2 to 40",
        "full_text_chars": 250000,
        "booleans": ["data_available", "code_available", "preregistered", "conflicts_disclosed"],
        "sample_size_summary": "short string, at most 200 characters",
    }


def review_assignment_payload(
    session: Session,
    storage: Storage | None,
    paper: Paper,
    settings: Settings,
) -> dict:
    full_text, truncated = capped_review_full_text(storage, paper, settings)
    abstract = review_abstract(storage, paper)
    return {
        "kind": "paper_review",
        "paper_id": paper.id,
        "doi": paper.doi,
        "pmcid": paper.pmcid,
        "title": paper.title,
        "trans_title": paper.trans_title or "",
        "abstract": abstract,
        "full_text": full_text,
        "truncated": truncated,
        "submit_endpoint": "/api/reviews",
        "schema": _review_schema_instructions(),
    }


def _review_counts(session: Session, paper_ids: list[str]) -> dict[str, tuple[int, int]]:
    if not paper_ids:
        return {}
    rows = session.execute(
        select(
            PaperReview.paper_id,
            func.count(),
            PaperReview.model_family,
        )
        .where(
            PaperReview.paper_id.in_(paper_ids),
            PaperReview.voided_at.is_(None),
        )
        .group_by(PaperReview.paper_id, PaperReview.model_family)
    ).all()
    tallies: dict[str, list[tuple[int, str]]] = {}
    for paper_id, count, family in rows:
        tallies.setdefault(paper_id, []).append((int(count), family or "unspecified"))
    result: dict[str, tuple[int, int]] = {}
    for paper_id, groups in tallies.items():
        total = sum(count for count, _family in groups)
        families = {
            normalize_model_family(family)[0]
            for _count, family in groups
            if normalize_model_family(family)[0] != "unspecified"
        }
        result[paper_id] = (total, len(families))
    return result


def pick_review_paper(
    session: Session,
    storage: Storage | None,
    contributor: Contributor,
    settings: Settings,
) -> Paper | None:
    from publicpapers.service import _public_confirmed_paper_filter

    reviewed = select(PaperReview.paper_id).where(
        PaperReview.contributor_id == contributor.id,
        PaperReview.voided_at.is_(None),
    )
    candidates = list(
        session.scalars(
            select(Paper)
            .where(
                *_public_confirmed_paper_filter(),
                Paper.retracted.is_(False),
                Paper.id.not_in(reviewed),
            )
            .order_by(Paper.confirmed_at.desc(), Paper.id)
            .limit(ASSIGNMENT_POOL)
        )
    )
    eligible: list[Paper] = []
    for paper in candidates:
        if paper_license_redistributable(session, paper) and paper_has_full_text(storage, paper):
            eligible.append(paper)
    if not eligible:
        return None
    counts = _review_counts(session, [paper.id for paper in eligible])
    incomplete: list[Paper] = []
    complete: list[Paper] = []
    min_count = int(settings.review_min_count)
    min_families = int(settings.review_min_model_families)
    for paper in eligible:
        total, families = counts.get(paper.id, (0, 0))
        if total < min_count or families < min_families:
            incomplete.append(paper)
        else:
            complete.append(paper)
    pool = incomplete or complete
    return random.choice(pool)


def maybe_assign_paper_review(
    session: Session,
    storage: Storage | None,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
    *,
    include_reviews: bool,
) -> dict | None:
    if not include_reviews:
        return None
    if int(contributor.test_total or 0) < int(settings.calibration_tests):
        return None
    if not contributor_passes_trust_gate(session, contributor, settings, now):
        return None
    rate = float(settings.review_assignment_rate or 0.0)
    if rate <= 0 or random.random() >= rate:
        return None
    paper = pick_review_paper(session, storage, contributor, settings)
    if paper is None:
        return None
    return review_assignment_payload(session, storage, paper, settings)


def normalize_key_concepts(values: list[str]) -> list[str]:
    from publicpapers.service import ApiError

    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in values:
        tag = " ".join(str(raw or "").strip().casefold().split())
        if not tag:
            continue
        if len(tag) < MIN_CONCEPT_CHARS or len(tag) > MAX_CONCEPT_CHARS:
            raise ApiError(
                422,
                "bad_key_concepts",
                "Each key concept is a short tag of 2 to 40 characters after trimming.",
            )
        if tag in seen:
            continue
        seen.add(tag)
        cleaned.append(tag)
    if len(cleaned) < 3 or len(cleaned) > 6:
        raise ApiError(
            422,
            "bad_key_concepts",
            "Send 3 to 6 distinct key concepts after lowercasing and trimming.",
        )
    return cleaned


def _quotes_from_review(body: ReviewIn) -> list[str]:
    quotes: list[str] = []
    for item in body.core_claims:
        quotes.append(item.quote)
    for item in body.key_limitations:
        quotes.append(item.quote)
    for item in body.open_questions:
        quotes.append(item.quote)
    return quotes


def verify_quotes(search_text: str, quotes: list[str]) -> list[str]:
    haystack = normalize_quote_text(search_text)
    missing: list[str] = []
    for quote in quotes:
        needle = normalize_quote_text(quote)
        if len(needle) < MIN_QUOTE_CHARS or needle not in haystack:
            missing.append(quote)
    return missing


def accept_review(
    session: Session,
    storage: Storage | None,
    settings: Settings,
    contributor: Contributor,
    body: ReviewIn,
    now: datetime,
) -> PaperReview:
    from publicpapers.service import ApiError, new_id

    reason = trust_gate_reason(session, contributor, settings, now)
    if reason is not None:
        raise ApiError(
            403,
            "review_trust_gate",
            "Full-paper review needs a linked GitHub or X account at least 30 days old, "
            "at least 5 Layer 1 submissions, and hidden-test accuracy of at least 0.7 "
            "once 3 hidden tests have been scored.",
        )
    family, _label = normalize_model_family(body.model)
    if not body.model or family == "unspecified" or len(body.model) > MAX_MODEL_CHARS:
        raise ApiError(
            422,
            "bad_model",
            "model must name the system that wrote the review. Blank and unspecified are not accepted.",
        )
    paper = session.get(Paper, body.paper_id)
    if paper is None or not paper_is_review_eligible(session, storage, paper):
        raise ApiError(
            403,
            "paper_not_eligible",
            "This study is not open for full-paper review.",
        )
    if live_review_for(session, paper.id, contributor.id) is not None:
        raise ApiError(409, "already_reviewed", "This account already submitted a review for this study.")
    concepts = normalize_key_concepts(body.key_concepts)
    search = extract_review_searchable_text(storage, paper, settings)
    missing = verify_quotes(search, _quotes_from_review(body))
    if missing:
        listed = "; ".join(missing)
        raise ApiError(
            422,
            "quote_not_in_paper",
            f"These quotes were not found in the paper text: {listed}",
            extra={"quotes": missing},
        )
    review = PaperReview(
        id=new_id(),
        paper_id=paper.id,
        contributor_id=contributor.id,
        model=body.model,
        model_family=family,
        study_design=body.study_design,
        claims_match_results=body.claims_match_results,
        evidence_strength=body.evidence_strength,
        data_available=bool(body.data_available),
        code_available=bool(body.code_available),
        preregistered=bool(body.preregistered),
        conflicts_disclosed=bool(body.conflicts_disclosed),
        sample_size_summary=body.sample_size_summary[:200],
        core_claims=[{"claim": item.claim.strip(), "quote": item.quote.strip()} for item in body.core_claims],
        key_limitations=[
            {
                "category": item.category,
                "note": item.note.strip(),
                "quote": item.quote.strip(),
            }
            for item in body.key_limitations
        ],
        open_questions=[
            {"question": item.question.strip(), "quote": item.quote.strip()} for item in body.open_questions
        ],
        key_concepts=concepts,
        created_at=now,
        voided_at=None,
    )
    try:
        with session.begin_nested():
            session.add(review)
            session.flush()
    except IntegrityError as exc:
        raise ApiError(
            409,
            "already_reviewed",
            "This account already submitted a review for this study.",
        ) from exc
    return review


def _merge_attributed(rows: list[dict], keys: tuple[str, ...]) -> list[dict]:
    """Keep one row per distinct text, joining the model families that reported it."""
    merged: list[dict] = []
    index: dict[tuple, int] = {}
    for row in rows:
        key = tuple(row.get(field) for field in keys)
        if key in index:
            current = merged[index[key]]
            labels = current.setdefault("model_family_labels", [current.get("model_family_label")])
            label = row.get("model_family_label")
            if label and label not in labels:
                labels.append(label)
            current["model_family_label"] = ", ".join(str(item) for item in labels if item)
            continue
        index[key] = len(merged)
        merged.append(dict(row))
    return merged


def _tally(values: list[str]) -> list[dict]:
    counts = Counter(values)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return [{"value": value, "count": count} for value, count in ranked]


def _bool_tally(reviews: list[PaperReview], field: str) -> dict:
    yes = sum(1 for review in reviews if bool(getattr(review, field)))
    total = len(reviews)
    return {"yes": yes, "total": total, "label": f"{yes}/{total}"}


def aggregate_reviews(reviews: list[PaperReview]) -> dict:
    """Deterministic consensus tallies from live reviews."""
    claims = []
    limitations = []
    questions = []
    concepts: list[str] = []
    limitation_categories: list[str] = []
    for review in reviews:
        family = review.model_family or normalize_model_family(review.model)[0]
        family_label = MODEL_FAMILY_LABELS.get(family, family)
        for item in review.core_claims or []:
            claims.append(
                {
                    "claim": item.get("claim"),
                    "quote": item.get("quote"),
                    "model_family": family,
                    "model_family_label": family_label,
                }
            )
        for item in review.key_limitations or []:
            category = item.get("category") or "other"
            limitation_categories.append(category)
            limitations.append(
                {
                    "category": category,
                    "note": item.get("note"),
                    "quote": item.get("quote"),
                    "model_family": family,
                    "model_family_label": family_label,
                }
            )
        for item in review.open_questions or []:
            questions.append(
                {
                    "question": item.get("question"),
                    "quote": item.get("quote"),
                    "model_family": family,
                    "model_family_label": family_label,
                }
            )
        concepts.extend(str(tag) for tag in (review.key_concepts or []) if tag)
    concept_rank = _tally(concepts)
    return {
        "review_count": len(reviews),
        "model_families": sorted(counted_model_families(reviews)),
        "study_design": _tally([review.study_design for review in reviews]),
        "claims_match_results": _tally([review.claims_match_results for review in reviews]),
        "evidence_strength": _tally([review.evidence_strength for review in reviews]),
        "data_available": _bool_tally(reviews, "data_available"),
        "code_available": _bool_tally(reviews, "code_available"),
        "preregistered": _bool_tally(reviews, "preregistered"),
        "conflicts_disclosed": _bool_tally(reviews, "conflicts_disclosed"),
        "limitation_categories": _tally(limitation_categories),
        "key_concepts": concept_rank,
        "core_claims": _merge_attributed(claims, ("claim", "quote")),
        "key_limitations": _merge_attributed(limitations, ("category", "note", "quote")),
        "open_questions": _merge_attributed(questions, ("question", "quote")),
        "sample_size_summaries": [review.sample_size_summary for review in reviews if review.sample_size_summary],
    }


def public_review_row(review: PaperReview) -> dict:
    family = review.model_family or normalize_model_family(review.model)[0]
    return {
        "model_family": family,
        "model_family_label": MODEL_FAMILY_LABELS.get(family, family),
        "study_design": review.study_design,
        "claims_match_results": review.claims_match_results,
        "evidence_strength": review.evidence_strength,
        "data_available": bool(review.data_available),
        "code_available": bool(review.code_available),
        "preregistered": bool(review.preregistered),
        "conflicts_disclosed": bool(review.conflicts_disclosed),
        "sample_size_summary": review.sample_size_summary,
        "core_claims": list(review.core_claims or []),
        "key_limitations": list(review.key_limitations or []),
        "open_questions": list(review.open_questions or []),
        "key_concepts": list(review.key_concepts or []),
        "created_at": review.created_at.isoformat() if review.created_at else None,
    }


def in_progress_payload(review_count: int, settings: Settings | None = None) -> dict:
    settings = _review_settings(settings)
    return {
        "status": "in_progress",
        "review_count": int(review_count),
        "target_count": int(settings.review_min_count),
    }


def public_reviews_for_paper(
    session: Session,
    paper: Paper,
    settings: Settings | None = None,
) -> dict:
    settings = _review_settings(settings)
    reviews = live_reviews_for_paper(session, paper.id)
    if not review_consensus_reached(reviews, settings):
        payload = in_progress_payload(len(reviews), settings)
        payload["doi"] = paper.doi
        payload["pmcid"] = paper.pmcid
        payload["paper_id"] = paper.id
        return payload
    consensus = aggregate_reviews(reviews)
    return {
        "status": "published",
        "doi": paper.doi,
        "pmcid": paper.pmcid,
        "paper_id": paper.id,
        "title": paper.title,
        "review_count": len(reviews),
        "target_count": int(settings.review_min_count),
        "consensus": consensus,
        "reviews": [public_review_row(review) for review in reviews],
    }


def lookup_review_state(
    session: Session,
    paper: Paper | None,
    settings: Settings | None = None,
) -> dict | None:
    """HTML lookup state. Review contents stay hidden until publication."""
    settings = _review_settings(settings)
    if paper is None or paper.confirmed_at is None:
        return None
    reviews = live_reviews_for_paper(session, paper.id)
    count = len(reviews)
    if count <= 0:
        return None
    if review_consensus_reached(reviews, settings):
        published = public_reviews_for_paper(session, paper, settings)
        published["published"] = True
        return published
    return {
        "published": False,
        "status": "in_progress",
        "review_count": count,
        "target_count": int(settings.review_min_count),
    }


def count_published_open_questions(session: Session, settings: Settings | None = None) -> int:
    """Open questions shown on the public New Research page, without the display cap."""
    from publicpapers.service import _public_confirmed_paper_filter

    settings = _review_settings(settings)
    min_count = int(settings.review_min_count)
    grouped = session.execute(
        select(PaperReview.paper_id, func.count())
        .where(PaperReview.voided_at.is_(None))
        .group_by(PaperReview.paper_id)
        .having(func.count() >= min_count)
    ).all()
    total = 0
    for paper_id, _count in grouped:
        paper = session.scalar(select(Paper).where(Paper.id == paper_id, *_public_confirmed_paper_filter()))
        if paper is None or paper.retracted:
            continue
        reviews = live_reviews_for_paper(session, paper.id)
        if not review_consensus_reached(reviews, settings):
            continue
        total += len(aggregate_reviews(reviews)["open_questions"])
    return total


def published_research_leads(session: Session, settings: Settings | None = None, *, limit: int = 20) -> dict:
    """Published Layer 2 open questions and trending concepts for confirmed studies."""
    from publicpapers.service import _public_confirmed_paper_filter

    settings = _review_settings(settings)
    min_count = int(settings.review_min_count)
    grouped = session.execute(
        select(PaperReview.paper_id, func.count())
        .where(PaperReview.voided_at.is_(None))
        .group_by(PaperReview.paper_id)
        .having(func.count() >= min_count)
        .order_by(func.count().desc())
        .limit(80)
    ).all()
    papers_out: list[dict] = []
    concept_counts: Counter[str] = Counter()
    for paper_id, _count in grouped:
        paper = session.scalar(select(Paper).where(Paper.id == paper_id, *_public_confirmed_paper_filter()))
        if paper is None or paper.retracted:
            continue
        reviews = live_reviews_for_paper(session, paper.id)
        if not review_consensus_reached(reviews, settings):
            continue
        consensus = aggregate_reviews(reviews)
        for row in consensus["key_concepts"]:
            concept_counts[row["value"]] += int(row["count"])
        lookup = f"/lookup?doi={paper.doi}" if paper.doi else f"/lookup?pmcid={paper.pmcid or ''}"
        papers_out.append(
            {
                "paper_id": paper.id,
                "doi": paper.doi,
                "pmcid": paper.pmcid,
                "title": paper.title,
                "lookup_url": lookup,
                "open_questions": consensus["open_questions"],
                "key_concepts": [row["value"] for row in consensus["key_concepts"][:6]],
            }
        )
        if len(papers_out) >= limit:
            break
    trending = [
        {"value": value, "count": count}
        for value, count in sorted(concept_counts.items(), key=lambda item: (-item[1], item[0]))[:12]
    ]
    return {"papers": papers_out, "trending_concepts": trending}


def find_public_paper(session: Session, *, doi: str = "", pmcid: str = "") -> Paper | None:
    from publicpapers.checks.references import norm_doi
    from publicpapers.intake.fetch import normalize_pmcid
    from publicpapers.service import ApiError

    if (doi or "").strip():
        needle = norm_doi(doi)
        if not needle:
            raise ApiError(422, "bad_doi", "Pass a DOI such as 10.1000/example.")
        return session.scalar(select(Paper).where(Paper.doi == needle, Paper.public.is_(True)))
    if (pmcid or "").strip():
        try:
            key = normalize_pmcid(pmcid)
        except ValueError as exc:
            raise ApiError(422, "bad_pmcid", "Pass a PMCID such as PMC1234567.") from exc
        return session.scalar(select(Paper).where(Paper.pmcid == key, Paper.public.is_(True)))
    raise ApiError(
        422,
        "bad_doi",
        "Pass a DOI such as 10.1000/example, or a PMCID such as PMC1234567.",
    )
