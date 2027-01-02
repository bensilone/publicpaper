"""Assignment, submission, consensus, and the public read models.

Unconfirmed submissions stay in the database. Public serializers read a paper
only after every one of its items has cleared its threshold.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
import random
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import String, and_, case, cast, delete, exists, false, func, literal, or_, select, text, union, union_all
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased, load_only

from publicpapers.calibration import (
    active_bank_specs,
    import_bank_specs,
    is_burned_public_item,
    load_bank_bytes,
    load_bank_file,
)
from publicpapers.checks.coerce import normalize_extraction
from publicpapers.checks.errors import ExtractionError
from publicpapers.checks.runner import infer_check, run_check
from publicpapers.assignment_filters import AssignmentFilter, paper_filter_clauses, row_matches_filter
from publicpapers.config import Settings
from publicpapers.fields import ANY, FIELD_LABELS, FIELDS
from publicpapers.fingerprint import canonical_reference_citation, fingerprint
from publicpapers.grounding import assert_grounded
from publicpapers.intake.fetch import (
    DocumentTooLarge,
    NotOpenAccess,
    UpstreamError,
    normalize_pmcid,
    pmcid_for_doi,
    pmcid_from_allowed_url,
)
from publicpapers.intake.jats import reference_is_assignable
from publicpapers.intake.pipeline import VersionFixed, ingest_xml
from publicpapers.labels import (
    CLEAN_LABELS,
    CONFIRMING_LABELS,
    CONSISTENT,
    SUBSTANTIVE_LABELS,
    FLAG_LABELS,
    INCONSISTENT,
    NOT_APPLICABLE,
    GRIMMER_INCONCLUSIVE,
    LABEL_DETAIL,
    finding_tier,
    grimmer_inconclusive_note,
    is_flag,
    label_list_for_kind,
    label_text,
    labels_for_kind,
)
from publicpapers.presentation import (
    decorate_finding_display,
    paper_lookup_href,
    present_findings,
    quote_snippet,
    strip_leading_abstract_heading,
    top_finding_label,
)
from publicpapers.model_family import MODEL_FAMILY_LABELS, normalize_model_family
from publicpapers.models import (
    ApiToken,
    ClusterFlag,
    Contributor,
    Contribution,
    Item,
    Lead,
    Lease,
    CorpusPaper,
    MetadataSuggestion,
    OpenQuestion,
    Paper,
    PaperReview,
    PrivateLog,
    Submission,
)
from publicpapers.checks.references import norm_doi
from publicpapers.resolver import WorkResolver
from publicpapers.identity import account_created_at, avatar_href, display_login, profile_href
from publicpapers.scoring import (
    Person,
    Touch,
    cap_young_account_weights,
    decide,
    new_account_cluster_ids,
    same_day_groups,
    touch_weight,
    young_account_ids,
)
from publicpapers.suggestions import METADATA_CHECK_KIND, suggester_blocked_item_ids, voted_check_item_ids
from publicpapers.storage import Storage
from publicpapers.topics import SUBCATEGORIES, resolve_topic_name

logger = logging.getLogger("publicpapers")
# Exact text returned by GET. Restore and reevaluate leave this void in place.
REOPEN_VOID_REASON = "item reopened for full resubmission"
RELEASED_LEASE_VOID_REASON = "submitted on released lease"
# Self-withdraw keeps the row. Restore leaves this prefix in place.
WITHDRAW_VOID_PREFIX = "withdrawn:"
WITHDRAW_REASON_MIN = 10
WITHDRAW_REASON_MAX = 500
CANNOT_WITHDRAW_MESSAGE = "This submission cannot be withdrawn."
_ID_TOKEN = re.compile(r"^[0-9a-f-]{1,36}$")
_stats_lock = threading.Lock()
_stats_cv = threading.Condition(_stats_lock)
_stats_refreshing = False
_stats_cached_at: datetime | None = None
_stats_cached: dict | None = None
# Field totals change slowly. The homepage cache is short; this one stays
# longer so a backfill does not regroup the corpus on every refresh.
_FIELD_CACHE_SECONDS = 600
_field_cached_at: datetime | None = None
_field_cached: tuple[list[dict], list[dict], list[dict], list[dict], list[dict], list[dict]] | None = None
_findings_lock = threading.Lock()
_findings_cached_at: datetime | None = None
_findings_cached: dict | None = None
_findings_count_lock = threading.Lock()
_findings_count_cache: dict[tuple, tuple[datetime, int]] = {}
_FINDINGS_PAGE_CAP = 40
# Ranked cohort ids. Keyed by engine bind and frontier size so two databases
# never share a result. The guard is held only while reading or writing the
# dict. Each key has its own fill lock so one slow aggregate does not block
# a different bind, and concurrent callers for the same key wait for one fill.
_frontier_cache_guard = threading.Lock()
_frontier_cache: dict[tuple[int, int], tuple[float, tuple[str, ...]]] = {}
_frontier_fill_locks: dict[tuple[int, int], threading.Lock] = {}
# Leaderboard rows. Keyed by engine bind, limit, and a stable window name so
# two databases never share a result and a rolling `since` still hits. The
# guard is held only while reading or writing the dict. Each key has its own
# fill lock so one slow aggregate does not block a different bind or window.
_leaderboard_cache_guard = threading.Lock()
_leaderboard_cache: dict[tuple[int, int, str], tuple[float, tuple[dict, ...]]] = {}
_leaderboard_fill_locks: dict[tuple[int, int, str], threading.Lock] = {}

# Public check names. The machine value is what confirmed evidence stores.
FINDING_KINDS = (
    ("grim", "GRIM"),
    ("grimmer", "GRIMMER"),
    ("pvalue", "p-value"),
    ("reference", "Reference"),
    ("rng_match", "RNG match"),
    ("pct_count", "Percent"),
    ("flow_count", "Participant flow"),
    ("regression_row", "Regression row"),
    ("ratio_ci", "Ratio interval"),
    ("sig_stars", "Significance markers"),
    ("effect_ci", "Effect interval"),
    ("arm_sum", "Group totals"),
    ("pooled_effect", "Pooled estimate"),
    ("diagnostic", "Diagnostic counts"),
    ("f1", "F1"),
    ("segmentation", "Overlap"),
    ("trial_registry", "Trial registry"),
    ("editorial_notice", "Publisher notice"),
    ("sheet_pattern", "Supplement"),
    ("code_consistency", "Code"),
)
_FINDING_KIND_LABELS = dict(FINDING_KINDS)
_FINDING_KIND_VALUES = frozenset(_FINDING_KIND_LABELS)
_LEADERBOARD_WINDOWS = {"30d": 30, "7d": 7}
FINDINGS_ITEM_PAGE_SIZE = 20
FINDINGS_PAPER_PAGE_SIZE = 10
_FINDINGS_AUTHOR_LIMIT = 120
_FINDINGS_CATEGORY_LIMIT = 80

_DEV_LOGIN = re.compile(r"^[A-Za-z0-9-]{1,39}$")
_PUBLIC_EVIDENCE = {
    "check",
    "consistent",
    "mean",
    "sd",
    "n",
    "decimal_places",
    "sd_kind",
    "sd_divisor",
    "low",
    "high",
    "reason",
    "note",
    "message",
    "test",
    "statistic",
    "df",
    "df2",
    "tails",
    "p_reported",
    "comparison",
    "p_recomputed",
    "p_interval",
    "alpha",
    "intervals_overlap",
    "resolved",
    "doi",
    "retracted",
    "record_title",
    "record_year",
    "record_authors",
    "title_similarity",
    "authors_jaccard",
    "authors_printed_matched",
    "year_matches",
    "title_matches",
    "authors_match",
    "doi_matches",
    "source",
    "possible_totals",
    "total",
    "sum_of_squares",
    "generator",
    "seed",
    "distribution",
    "offset",
    "a",
    "b",
    "max_residual",
    "chance_probability",
    "location",
    "column",
    "disclosed",
    "integer",
    "summary",
    "beta",
    "se",
    "se_low",
    "se_high",
    "se_from_ci",
    "ci_low",
    "ci_high",
    "estimate",
    "ratio",
    "stars",
    "crit",
    "method",
    "rows",
    "outcome",
    "verdict",
    "file",
    "line_start",
    "line_end",
    "explanation",
    "permalink",
    "pinned_version",
    "parts",
    "subgroups",
    "pooled",
    "tp",
    "fp",
    "tn",
    "fn",
    "sens",
    "spec",
    "ppv",
    "npv",
    "lr_pos",
    "lr_neg",
    "youden",
    "prevalence",
    "accuracy",
    "precision",
    "recall",
    "f1",
    "iou",
    "dice",
    "nct_id",
    "enrollment",
    "enrollment_type",
    "registry_enrollment",
    "registry_enrollment_type",
    "arm_count",
    "registry_arms",
    "primary_outcome_count",
    "registry_outcomes",
    "notices",
    "notice_doi",
    "lookup",
    "columns",
    "pattern",
}


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str | None = None,
        extra: dict | None = None,
    ):
        self.status = status
        self.code = code
        self.message = message or code
        self.extra = extra or {}
        super().__init__(self.message)


def new_id() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_dt(value: str) -> datetime:
    text = value.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    return as_utc(parsed)


def private_log(
    session: Session,
    storage: Storage,
    *,
    kind: str,
    payload: dict,
    paper_id: str | None = None,
    item_id: str | None = None,
    contributor_id: str | None = None,
) -> None:
    row = PrivateLog(
        id=new_id(),
        kind=kind,
        paper_id=paper_id,
        item_id=item_id,
        contributor_id=contributor_id,
        payload=payload,
        created_at=utcnow(),
    )
    session.add(row)
    session.flush()
    blob = json.dumps(payload, default=str, sort_keys=True).encode()
    key = f"private-logs/{row.id}.json"
    pending = session.info.get("defer_storage")
    if pending is not None:
        pending.append((storage, key, blob, "application/json"))
        return
    storage.put_bytes(key, blob, "application/json")


def discard_deferred_storage(session: Session) -> None:
    """Drop private-log uploads that belonged to a rolled-back transaction."""
    session.info["defer_storage"] = []


def flush_deferred_storage(session: Session) -> None:
    """Upload private-log copies after the request transaction commits.

    Row locks are released by that commit, so a slow GCS write cannot hold
    the contributor or the lease.
    """
    pending = session.info.pop("defer_storage", None) or []
    for storage, key, blob, content_type in pending:
        try:
            storage.put_bytes(key, blob, content_type)
        except Exception:
            logger.warning("private_log upload failed key=%s", key)


def _public_float(value: float) -> float:
    """Six decimal places, except a non-zero value that would collapse to 0.

    F(1, 44) = 109.71 is about 1.6e-13. round(that, 6) is 0.0, which is a
    display problem. The check already compared the full value.
    """
    rounded = round(value, 6)
    if rounded == 0.0 and value != 0.0:
        return value
    return rounded


def sanitize_evidence(evidence: dict | None) -> dict:
    if not evidence:
        return {}
    public: dict = {}
    for key, value in evidence.items():
        if key not in _PUBLIC_EVIDENCE:
            continue
        # p values stay at full precision. Six-decimal rounding turned 1.2e-6 into 1e-6.
        if key in {"p_recomputed", "p_interval"}:
            public[key] = value
        elif isinstance(value, float):
            public[key] = _public_float(value)
        elif isinstance(value, list) and value and isinstance(value[0], float):
            public[key] = [_public_float(item) for item in value]
        else:
            public[key] = value
    return public


def _runtime_settings(settings: Settings | None) -> Settings:
    if settings is not None:
        return settings
    from publicpapers.config import get_settings

    return get_settings()


def _load_private_bank_specs(session: Session, storage: Storage, settings: Settings) -> list[dict]:
    """Active private-bank specs. Empty is allowed; callers fall back safely."""
    now = utcnow()
    specs = active_bank_specs(session, now)
    if specs:
        return specs
    path = (settings.calibration_bank_path or "").strip()
    if path:
        try:
            _rotation, loaded = load_bank_file(path)
            import_bank_specs(session, loaded, now=now, new_id=new_id)
            specs = active_bank_specs(session, now)
            if specs:
                logger.info("calibration bank imported from configured path count=%s", len(specs))
                return specs
        except Exception as exc:
            logger.warning("calibration bank path unreadable: %s", type(exc).__name__)
    key = (settings.calibration_bank_gcs_key or "").strip()
    if key:
        try:
            blob = storage.get_bytes(key)
            _rotation, loaded = load_bank_bytes(blob)
            import_bank_specs(session, loaded, now=now, new_id=new_id)
            specs = active_bank_specs(session, now)
            if specs:
                logger.info("calibration bank imported from configured object count=%s", len(specs))
                return specs
        except Exception as exc:
            logger.warning("calibration bank object unreadable: %s", type(exc).__name__)
    return []


def _calibration_paper(session: Session, storage: Storage, specs: list[dict]) -> Paper:
    existing = session.scalar(select(Paper).where(Paper.source == "calibration"))
    blob = json.dumps(
        [{"slug": spec.get("slug"), "kind": spec["kind"], "text": spec["text"]} for spec in specs],
        sort_keys=True,
    ).encode()
    digest = "sha256:" + hashlib.sha256(blob).hexdigest()
    if existing is not None:
        return existing
    paper = Paper(
        id=new_id(),
        pmcid=None,
        doi=None,
        title="Calibration items",
        authors=[],
        year=None,
        field="other",
        license=None,
        source="calibration",
        public=False,
        content_hash=digest,
        storage_key="",
        byte_size=len(blob),
        created_at=utcnow(),
    )
    session.add(paper)
    session.flush()
    paper.storage_key = storage.put_bytes(
        f"snapshots/{paper.id}/calibration.json",
        blob,
        "application/json",
    )
    session.flush()
    return paper


def ensure_hidden_tests(session: Session, storage: Storage, settings: Settings | None = None) -> Paper:
    """Plant active private-bank items. An empty bank logs a warning and keeps serving.

    Public answer keys are not loaded from this repository. If the private bank
    is empty, existing hidden items stay in place so a deploy still assigns.
    """
    resolved = _runtime_settings(settings)
    specs = _load_private_bank_specs(session, storage, resolved)
    paper = session.scalar(select(Paper).where(Paper.source == "calibration"))
    if not specs:
        logger.warning("calibration bank empty; hidden tests fall back to already planted items")
        if paper is not None:
            return paper
        return _calibration_paper(session, storage, [])
    for spec in specs:
        assert_grounded(spec["answer_key"], spec["text"], spec["text"], spec["kind"])
    paper = _calibration_paper(session, storage, specs)
    existing_items = list(
        session.scalars(select(Item).where(Item.paper_id == paper.id, Item.is_hidden_test.is_(True)))
    )
    by_bank = {item.calibration_bank_id: item for item in existing_items if item.calibration_bank_id}
    by_text = {item.text: item for item in existing_items}
    active_ids = set()
    now = utcnow()
    bank_live = True
    for position, spec in enumerate(specs):
        bank_id = spec.get("bank_id")
        active_ids.add(bank_id)
        item = by_bank.get(bank_id) or by_text.get(spec["text"])
        if item is None:
            session.add(
                Item(
                    id=new_id(),
                    paper_id=paper.id,
                    kind=spec["kind"],
                    position=position,
                    text=spec["text"],
                    is_hidden_test=True,
                    answer_key=spec["answer_key"],
                    calibration_bank_id=bank_id,
                )
            )
            continue
        item.kind = spec["kind"]
        item.position = position
        item.text = spec["text"]
        item.answer_key = spec["answer_key"]
        item.calibration_bank_id = bank_id
        item.retired_at = None
        item.is_hidden_test = True
    for item in existing_items:
        if item.calibration_bank_id and item.calibration_bank_id not in active_ids:
            if item.retired_at is None:
                item.retired_at = now
        elif bank_live and is_burned_public_item(item.text) and item.retired_at is None:
            # Serving stops as soon as a private bank is live. History stays.
            item.retired_at = now
    if bank_live:
        retire_burned_public_hidden_tests(session, now)
    session.flush()
    return paper


def retire_burned_public_hidden_tests(session: Session, now: datetime | None = None) -> int:
    """Retire the four burned public hidden items. Safe to call more than once.

    The rolled-back image ignores ``retired_at`` when it assigns hidden tests,
    and its ``ensure_hidden_tests`` returns as soon as the calibration paper
    exists, so it does not clear ``retired_at``. New boot and the consensus
    job still re-retire these rows in case a later write reopened them.
    """
    moment = now or utcnow()
    retired = 0
    for item in session.scalars(select(Item).where(Item.is_hidden_test.is_(True))):
        if is_burned_public_item(item.text) and item.retired_at is None:
            item.retired_at = moment
            retired += 1
    if retired:
        session.flush()
    return retired


def _sign_in_hint(settings: Settings) -> str:
    base = settings.public_base_url.rstrip("/")
    return (
        f"A command-line agent can POST {base}/api/auth/device. "
        f"Or ask a human to open {base}/auth/github or {base}/auth/x and paste the token back. "
        "Send it as Authorization: Bearer <token>."
    )


def contributor_from_bearer(
    session: Session,
    settings: Settings,
    token: str,
    *,
    dev_created_at: str | None = None,
    dev_github_id: str | None = None,
) -> Contributor:
    hint = _sign_in_hint(settings)
    if token.startswith("dev:"):
        if not settings.dev_auth:
            raise ApiError(
                401,
                "dev_token_disabled",
                "Development tokens are not accepted on this server. " + hint,
            )
        login = token[4:]
        if not _DEV_LOGIN.match(login):
            raise ApiError(
                401,
                "dev_token_invalid",
                "A development token looks like dev:<github_login>, "
                "using letters, digits, and hyphens. " + hint,
            )
        github_id = dev_github_id or f"dev:{login}"
        if not _DEV_LOGIN.match(github_id) and not github_id.startswith("dev:"):
            raise ApiError(
                401,
                "dev_token_invalid",
                "The development GitHub id was not accepted. " + hint,
            )
        existing = session.scalar(select(Contributor).where(Contributor.github_id == github_id))
        if existing is not None:
            return existing
        created = _parse_dt(dev_created_at) if dev_created_at else utcnow()
        row = Contributor(
            id=new_id(),
            github_id=github_id,
            github_login=login,
            github_created_at=created,
            created_at=utcnow(),
            fields=[],
            kinds=[],
            recency="any",
            payout_account=None,
            test_correct=0,
            test_total=0,
        )
        session.add(row)
        session.flush()
        return row
    digest = hashlib.sha256(token.encode()).hexdigest()
    found = session.scalar(select(ApiToken).where(ApiToken.token_hash == digest))
    if found is None:
        raise ApiError(
            401,
            "token_invalid",
            "That token is not valid or was revoked. " + hint,
        )
    contributor = session.get(Contributor, found.contributor_id)
    if contributor is None or contributor.merged_into_id:
        raise ApiError(
            401,
            "token_invalid",
            "That token is not valid or was revoked. " + hint,
        )
    if found.expires_at is not None and as_utc(found.expires_at) <= utcnow():
        raise ApiError(
            401,
            "token_expired",
            "That token expired. Sign in again, or rotate the key with POST /api/me/tokens/rotate before it expires. "
            + hint,
        )
    _touch_token_last_used(session, found)
    return contributor


TOKEN_CAP = 10


def _token_digest(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


TOKEN_TTL_DAYS = 90
TOKEN_LAST_USED_WRITE_SECONDS = 900


def _token_expiry(ttl_days: int | None = None):
    days = TOKEN_TTL_DAYS if ttl_days is None else int(ttl_days)
    if days <= 0:
        days = TOKEN_TTL_DAYS
    return utcnow() + timedelta(days=days)


def _touch_token_last_used(session: Session, row: ApiToken) -> None:
    """Record last use at most once per TOKEN_LAST_USED_WRITE_SECONDS."""
    now = utcnow()
    previous = row.last_used_at
    if previous is not None and (now - as_utc(previous)).total_seconds() < TOKEN_LAST_USED_WRITE_SECONDS:
        return
    row.last_used_at = now
    session.flush()


def issue_token(session: Session, contributor: Contributor, *, ttl_days: int | None = None) -> str:
    """Issue one token. Older tokens stay active, up to 10 per account.

    If this key would make 11, the oldest keys go first, ordered by
    created_at and then by id. New keys expire after token_ttl_days.
    """
    existing = list(
        session.scalars(
            select(ApiToken)
            .where(ApiToken.contributor_id == contributor.id)
            .order_by(ApiToken.created_at.asc(), ApiToken.id.asc())
        )
    )
    overflow = len(existing) - (TOKEN_CAP - 1)
    if overflow > 0:
        for row in existing[:overflow]:
            session.delete(row)
        session.flush()
    raw = "pp_" + secrets.token_urlsafe(32)
    session.add(
        ApiToken(
            id=new_id(),
            contributor_id=contributor.id,
            token_hash=_token_digest(raw),
            created_at=utcnow(),
            expires_at=_token_expiry(ttl_days),
            last_used_at=None,
        )
    )
    session.flush()
    return raw


def list_api_tokens(session: Session, contributor: Contributor, current_token: str) -> list[dict]:
    """Active keys for this account, newest first. Hashes and raw keys are omitted."""
    digest = _token_digest(current_token) if current_token.startswith("pp_") else ""
    rows = session.scalars(
        select(ApiToken)
        .where(ApiToken.contributor_id == contributor.id)
        .order_by(ApiToken.created_at.desc(), ApiToken.id.desc())
    )
    return [
        {
            "id": row.id,
            "created_at": as_utc(row.created_at).isoformat(),
            "expires_at": as_utc(row.expires_at).isoformat() if row.expires_at is not None else None,
            "last_used_at": as_utc(row.last_used_at).isoformat() if row.last_used_at is not None else None,
            "is_current": bool(digest) and row.token_hash == digest,
        }
        for row in rows
    ]


def rotate_api_token(
    session: Session,
    contributor: Contributor,
    current_token: str,
    *,
    ttl_days: int | None = None,
) -> dict:
    """Issue a new key and revoke the key used on this request."""
    digest = _token_digest(current_token) if current_token.startswith("pp_") else ""
    current = None
    if digest:
        current = session.scalar(select(ApiToken).where(ApiToken.token_hash == digest))
    if current is None or current.contributor_id != contributor.id:
        raise ApiError(401, "token_invalid", "That token is not valid or was revoked.")
    revoked_id = current.id
    session.delete(current)
    session.flush()
    raw = issue_token(session, contributor, ttl_days=ttl_days)
    issued = session.scalar(select(ApiToken).where(ApiToken.token_hash == _token_digest(raw)))
    return {
        "token": raw,
        "token_type": "Bearer",
        "id": issued.id if issued is not None else "",
        "expires_at": as_utc(issued.expires_at).isoformat() if issued is not None and issued.expires_at else None,
        "revoked_id": revoked_id,
        "message": (
            "This key expires. The previous key on this request is revoked. "
            "Store the new token; it is shown only once."
        ),
    }


def rotate_api_token_by_id(
    session: Session,
    token_id: str,
    *,
    ttl_days: int | None = None,
) -> dict:
    """Operator rotation. Issues a new key for the same account and revokes token_id."""
    row = session.get(ApiToken, token_id)
    if row is None:
        raise ApiError(404, "token_not_found", "No API key with that id.")
    contributor = session.get(Contributor, row.contributor_id)
    if contributor is None:
        raise ApiError(404, "token_not_found", "No API key with that id.")
    session.delete(row)
    session.flush()
    raw = issue_token(session, contributor, ttl_days=ttl_days)
    issued = session.scalar(select(ApiToken).where(ApiToken.token_hash == _token_digest(raw)))
    return {
        "token": raw,
        "id": issued.id if issued is not None else "",
        "contributor_id": contributor.id,
        "expires_at": as_utc(issued.expires_at).isoformat() if issued is not None and issued.expires_at else None,
        "revoked_id": token_id,
    }


def revoke_api_token(session: Session, contributor: Contributor, token_id: str) -> None:
    row = session.get(ApiToken, token_id)
    if row is None or row.contributor_id != contributor.id:
        raise ApiError(404, "token_not_found", "No API key with that id belongs to this account.")
    session.delete(row)
    session.flush()


def revoke_api_tokens(
    session: Session,
    contributor: Contributor,
    current_token: str,
    *,
    keep_current: bool,
) -> int:
    """Revoke keys for this account. keep_current leaves the key used on this request."""
    digest = _token_digest(current_token) if current_token.startswith("pp_") else ""
    rows = list(
        session.scalars(select(ApiToken).where(ApiToken.contributor_id == contributor.id))
    )
    revoked = 0
    for row in rows:
        if keep_current and digest and row.token_hash == digest:
            continue
        session.delete(row)
        revoked += 1
    session.flush()
    return revoked


def _new_contributor(**identity) -> Contributor:
    return Contributor(
        id=new_id(),
        created_at=utcnow(),
        fields=[],
        kinds=[],
        recency="any",
        payout_account=None,
        test_correct=0,
        test_total=0,
        **identity,
    )


def upsert_github_contributor(
    session: Session, profile: dict, *, ttl_days: int | None = None
) -> tuple[Contributor, str]:
    github_id = str(profile["id"])
    login = str(profile["login"])
    created = _parse_dt(str(profile["created_at"]))
    row = session.scalar(select(Contributor).where(Contributor.github_id == github_id))
    if row is None:
        row = _new_contributor(
            github_id=github_id,
            github_login=login,
            github_created_at=created,
        )
        session.add(row)
        session.flush()
    else:
        row.github_login = login
        row.github_created_at = created
    token = issue_token(session, row, ttl_days=ttl_days)
    return row, token


def upsert_x_contributor(
    session: Session, profile: dict, *, ttl_days: int | None = None
) -> tuple[Contributor, str]:
    x_id = str(profile["id"])
    username = str(profile["username"]).lstrip("@")
    created = _parse_dt(str(profile["created_at"]))
    row = session.scalar(select(Contributor).where(Contributor.x_id == x_id))
    if row is None:
        row = _new_contributor(
            x_id=x_id,
            x_username=username,
            x_created_at=created,
        )
        session.add(row)
        session.flush()
    else:
        row.x_username = username
        row.x_created_at = created
    token = issue_token(session, row, ttl_days=ttl_days)
    return row, token


def link_github_identity(session: Session, contributor: Contributor, profile: dict) -> Contributor:
    github_id = str(profile["id"])
    login = str(profile["login"])
    created = _parse_dt(str(profile["created_at"]))
    taken = session.scalar(select(Contributor).where(Contributor.github_id == github_id))
    if taken is not None and taken.id != contributor.id:
        raise ApiError(
            409,
            "identity_taken",
            "That GitHub account is already linked to another Public Paper contributor.",
        )
    if contributor.github_id and contributor.github_id != github_id:
        raise ApiError(
            409,
            "identity_already_linked",
            "This contributor already has a different GitHub account linked.",
        )
    contributor.github_id = github_id
    contributor.github_login = login
    contributor.github_created_at = created
    session.flush()
    return contributor


def link_x_identity(session: Session, contributor: Contributor, profile: dict) -> Contributor:
    x_id = str(profile["id"])
    username = str(profile["username"]).lstrip("@")
    created = _parse_dt(str(profile["created_at"]))
    taken = session.scalar(select(Contributor).where(Contributor.x_id == x_id))
    if taken is not None and taken.id != contributor.id:
        raise ApiError(
            409,
            "identity_taken",
            "That X account is already linked to another Public Paper contributor.",
        )
    if contributor.x_id and contributor.x_id != x_id:
        raise ApiError(
            409,
            "identity_already_linked",
            "This contributor already has a different X account linked.",
        )
    contributor.x_id = x_id
    contributor.x_username = username
    contributor.x_created_at = created
    session.flush()
    return contributor


def unlink_identity(session: Session, contributor: Contributor, provider: str) -> Contributor:
    if provider not in {"github", "x"}:
        raise ApiError(422, "bad_provider", "provider must be github or x.")
    if provider == "github":
        if not contributor.github_id:
            raise ApiError(409, "identity_missing", "This contributor has no GitHub account linked.")
        if not contributor.x_id:
            raise ApiError(
                409,
                "identity_required",
                "Link another account before unlinking the last remaining identity.",
            )
        contributor.github_id = None
        contributor.github_login = None
        contributor.github_created_at = None
    else:
        if not contributor.x_id:
            raise ApiError(409, "identity_missing", "This contributor has no X account linked.")
        if not contributor.github_id:
            raise ApiError(
                409,
                "identity_required",
                "Link another account before unlinking the last remaining identity.",
            )
        contributor.x_id = None
        contributor.x_username = None
        contributor.x_created_at = None
    session.flush()
    return contributor


ITEM_KINDS = ("statistic", "table", "reference", "code_consistency", "metadata_check")


def _fold_name(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().casefold().replace(" ", "_")


def set_preferences(
    contributor: Contributor,
    fields: list[str] | None,
    recency: str | None,
    kinds: list[str] | None = None,
) -> None:
    """Update only the preferences that were sent. Omitted ones stay as they are.

    Names are case-insensitive. An empty list means every value of that
    preference, for fields and for kinds. ``any`` is sent on its own.
    """
    if fields is not None:
        if not isinstance(fields, list):
            raise ApiError(422, "bad_field", "fields must list a known field, or \"any\".")
        if not fields:
            contributor.fields = []
        else:
            cleaned: list[str] = []
            saw_any = False
            for raw in fields:
                field = _fold_name(raw)
                if not field:
                    raise ApiError(422, "bad_field", "fields must list a known field, or \"any\".")
                if field == ANY:
                    saw_any = True
                    continue
                if field not in FIELDS:
                    raise ApiError(422, "bad_field", "fields must list a known field, or \"any\".")
                if field not in cleaned:
                    cleaned.append(field)
            if saw_any and cleaned:
                raise ApiError(
                    422,
                    "bad_field",
                    "Send any on its own, or list specific fields.",
                )
            contributor.fields = [ANY] if saw_any else cleaned
    if recency is not None:
        folded = _fold_name(recency)
        if folded not in {"older", "newer", "any"}:
            raise ApiError(422, "bad_recency", "recency must be older, newer, or any.")
        contributor.recency = folded
    if kinds is None:
        return
    if not isinstance(kinds, list):
        raise ApiError(
            422,
            "bad_kind",
            "kinds must list statistic, table, reference, code_consistency, or metadata_check. "
            "Send [] to accept every check kind.",
        )
    if not kinds:
        contributor.kinds = []
        return
    chosen: list[str] = []
    for raw in kinds:
        kind = _fold_name(raw)
        if kind == "metadata":
            kind = "metadata_check"
        if kind in {"question_extraction", "discovery", "reproduction"}:
            raise ApiError(
                422,
                "not_selectable_kind",
                "question_extraction, discovery, and reproduction are part of every assignment. "
                "They are not a preference. About 30% of assignments are that work.",
            )
        if kind not in ITEM_KINDS and kind != "metadata_check":
            raise ApiError(
                422,
                "bad_kind",
                "kinds must list statistic, table, reference, code_consistency, or metadata_check. "
                "Send [] to accept every check kind.",
            )
        if kind not in chosen:
            chosen.append(kind)
    contributor.kinds = chosen


def _stored_kinds(contributor: Contributor) -> list[str]:
    return [kind for kind in (contributor.kinds or []) if kind in ITEM_KINDS]


def fields_with_items(session: Session) -> list[str]:
    """Fields that currently have an assignable public item.

    A field that is missing, including other when nothing is classified as
    other, has no items. Choosing it returns no_items.
    """
    rows = session.scalars(
        select(Paper.field)
        .join(Item, Item.paper_id == Paper.id)
        .where(
            Paper.public.is_(True),
            Item.is_hidden_test.is_(False),
            Item.retired_at.is_(None),
            Item.confirmed_at.is_(None),
        )
        .distinct()
    )
    found = {field for field in rows if field in FIELDS}
    return [field for field in FIELDS if field in found]


def preferences_public(session: Session, contributor: Contributor) -> dict:
    body = contributor_public(contributor)
    body["available_fields"] = fields_with_items(session)
    body["field_labels"] = {field: FIELD_LABELS[field] for field in FIELDS}
    return body


def release_stale_open_lease(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    now: datetime | None = None,
) -> str | None:
    """Release open leases that the new preferences no longer include.

    A lease that still matches is left open. Hidden calibration items follow
    kinds only. Returns one released lease id, or None when nothing changed.
    """
    now = now or utcnow()
    released_id = None
    _lock_contributor(session, contributor)
    for lease in _open_leases(session, contributor, now):
        if lease_matches_preferences(session, contributor, lease, settings):
            continue
        lease.released_at = now
        lease.release_reason = "preferences"
        released_id = lease.id
    return released_id


def lease_matches_preferences(
    session: Session,
    contributor: Contributor,
    lease: Lease,
    settings: Settings,
) -> bool:
    item = session.get(Item, lease.item_id)
    if item is None:
        return False
    kinds = _stored_kinds(contributor)
    from publicpapers.discovery import DISCOVERY_KINDS

    # Check-kind preferences do not cover discovery work, and they do not end it.
    if kinds and item.kind not in kinds and item.kind not in DISCOVERY_KINDS:
        return False
    if item.is_hidden_test:
        return True
    paper = session.get(Paper, item.paper_id)
    fields = [field for field in (contributor.fields or []) if field in FIELDS or field == ANY]
    if fields and ANY not in fields and (paper is None or paper.field not in fields):
        return False
    if paper is not None and paper.year is not None:
        if contributor.recency == "older" and paper.year >= settings.recency_cutoff_year:
            return False
        if contributor.recency == "newer" and paper.year < settings.recency_cutoff_year:
            return False
    return True


def contributor_public(contributor: Contributor) -> dict:
    from publicpapers.identity import (
        account_age_weight_for,
        account_created_at,
        display_login,
        linked_github,
        linked_x,
    )

    accuracy = None
    if contributor.test_total >= 3:
        accuracy = round(contributor.test_correct / contributor.test_total, 4)
    created = account_created_at(contributor)
    github_created = contributor.github_created_at
    return {
        "login": display_login(contributor),
        "github_created_at": None if github_created is None else as_utc(github_created).isoformat(),
        "fields": list(contributor.fields or []),
        "kinds": _stored_kinds(contributor) or list(ITEM_KINDS),
        "recency": contributor.recency,
        "test_total": contributor.test_total,
        "test_accuracy": accuracy,
        "github": linked_github(contributor),
        "x": linked_x(contributor),
        "account_created_at": created.isoformat(),
        "account_age_weight": account_age_weight_for(contributor),
    }


def _open_leases(session: Session, contributor: Contributor, now: datetime) -> list[Lease]:
    return list(
        session.scalars(
            select(Lease)
            .where(
                Lease.contributor_id == contributor.id,
                Lease.submitted_at.is_(None),
                Lease.released_at.is_(None),
                Lease.expires_at > now,
            )
            .order_by(Lease.created_at, Lease.id)
        )
    )


def _unhanded_reopen_lease(session: Session, contributor: Contributor, now: datetime) -> Lease | None:
    """A reopen lease the original account has not yet received."""
    for lease in _open_leases(session, contributor, now):
        if lease.purpose == "reopen" and lease.handed_at is None:
            return lease
    return None


def held_open_lease_exists(contributor_id: str, item_id_column, now: datetime):
    """Correlated probe: this account still holds an open lease on the outer item.

    The lookup is contributor_id plus item_id, so Postgres can use
    ix_leases_contributor_item instead of reading every lease for the account.
    """
    return exists(
        select(Lease.id).where(
            Lease.contributor_id == contributor_id,
            Lease.item_id == item_id_column,
            Lease.submitted_at.is_(None),
            Lease.released_at.is_(None),
            Lease.expires_at > now,
        )
    )


def _close_expired_leases(session: Session, contributor: Contributor, now: datetime) -> None:
    """Close timed-out leases so the open-lease unique index can accept the item again.

    Expired rows are not treated as a skip: the item may be offered again at once.
    """
    rows = session.scalars(
        select(Lease).where(
            Lease.contributor_id == contributor.id,
            Lease.submitted_at.is_(None),
            Lease.released_at.is_(None),
            Lease.expires_at <= now,
        )
    )
    for lease in rows:
        lease.released_at = now
        lease.release_reason = lease.release_reason or "expired"


_LEDGER_LOCK_IDS = {7432100143, 7432100144}


def _contributor_advisory_key(contributor_id: str) -> int:
    digest = hashlib.blake2b(f"contributor:{contributor_id}".encode(), digest_size=8).digest()
    key = int.from_bytes(digest, "big", signed=True)
    if key in _LEDGER_LOCK_IDS or key == 0:
        return key + 17
    return key


def _lock_contributor(session: Session, contributor: Contributor) -> None:
    """Serialize lease and submission writes for one account.

    Postgres takes a transaction-scoped advisory lock keyed by contributor id.
    That keeps lease caps, duplicate leases, and duplicate submissions intact
    without holding ``SELECT contributors.id FOR UPDATE`` across assignment
    ranking or consensus recompute. SQLite already serializes writers; the
    row lock is kept there so the call stays a no-op-compatible wait.
    """
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _contributor_advisory_key(contributor.id)},
        )
        return
    session.scalar(select(Contributor.id).where(Contributor.id == contributor.id).with_for_update())


def recently_released_lease_exists(
    contributor_id: str,
    item_id_column,
    settings: Settings,
    now: datetime,
):
    """Correlated probe: this account released the outer item inside the cooldown.

    Expired rows stay eligible. The lookup is contributor_id plus item_id, so
    Postgres can use ix_leases_contributor_item instead of reading every lease
    for the account.
    """
    return exists(
        select(Lease.id).where(
            Lease.contributor_id == contributor_id,
            Lease.item_id == item_id_column,
            Lease.released_at.is_not(None),
            Lease.released_at > now - timedelta(minutes=settings.lease_minutes),
            or_(Lease.release_reason.is_(None), Lease.release_reason != "expired"),
        )
    )


def _submitted_ids(contributor: Contributor):
    return select(Submission.item_id).where(Submission.contributor_id == contributor.id)


def submission_blocks_assignment_row(voided_at, void_reason: str | None) -> bool:
    """A live row, or a void that is not a self-withdraw, still blocks a new lease.

    Self-withdrawn rows stay for audit. The same account may be assigned the
    item again when the usual lease rules allow it. Operator voids and other
    sticky voids still occupy the item for that account. A void with no
    reason still blocks, matching the earlier SQL predicate.
    """
    if voided_at is None or void_reason is None:
        return True
    return not void_reason.startswith(WITHDRAW_VOID_PREFIX)


def submission_blocks_assignment():
    """SQL form of ``submission_blocks_assignment_row``.

    ``void_reason IS NULL`` stays blocking. ``NOT (voided_at IS NOT NULL AND
    void_reason LIKE 'withdrawn:%')`` would drop those rows under SQL NULL
    rules, so the probe keeps the three-way predicate.
    """
    return or_(
        Submission.voided_at.is_(None),
        Submission.void_reason.is_(None),
        ~Submission.void_reason.startswith(WITHDRAW_VOID_PREFIX),
    )


def blocking_submission_exists(contributor_id: str, item_id_column):
    """Correlated probe: this account still has a blocking row for the outer item.

    The lookup is contributor_id plus item_id. Postgres can satisfy it from
    ix_submissions_contributor_item_void, which includes voided_at and
    void_reason, so the anti-join does not bind the contributor's item list.
    """
    return exists(
        select(Submission.id).where(
            Submission.contributor_id == contributor_id,
            Submission.item_id == item_id_column,
            submission_blocks_assignment(),
        )
    )


def blocking_submitted_item_ids(
    session: Session,
    contributor_id: str,
    item_ids: list[str] | None = None,
) -> set[str]:
    """Blocking item ids for a bounded candidate list.

    Callers must pass the candidate ids already in hand. Assignment never
    loads every submission for the account and binds that list into NOT IN.
    """
    if not item_ids:
        return set()
    blocked: set[str] = set()
    for chunk in _id_chunks(list(dict.fromkeys(item_ids))):
        statement = select(
            Submission.item_id,
            Submission.voided_at,
            Submission.void_reason,
        ).where(
            Submission.contributor_id == contributor_id,
            Submission.item_id.in_(chunk),
        )
        for item_id, voided_at, void_reason in session.execute(statement):
            if submission_blocks_assignment_row(voided_at, void_reason):
                blocked.add(item_id)
    return blocked


def _hidden_remaining(session: Session, contributor: Contributor, settings: Settings, now: datetime) -> list[Item]:
    """Active hidden tests this account has not already taken.

    The item read uses the partial index on live hidden tests. Submission,
    release, and hold checks then run only for those ids.
    """
    statement = select(Item).where(
        Item.is_hidden_test.is_(True),
        Item.retired_at.is_(None),
    )
    kinds = _stored_kinds(contributor)
    if kinds:
        statement = statement.where(Item.kind.in_(kinds))
    from publicpapers.item_quality import item_is_complete

    candidates = [item for item in session.scalars(statement) if item_is_complete(item)]
    item_ids = [item.id for item in candidates]
    submitted: set[str] = set()
    released: set[str] = set()
    held: set[str] = set()
    if item_ids:
        for chunk in _id_chunks(item_ids):
            submitted.update(
                session.scalars(
                    select(Submission.item_id).where(
                        Submission.contributor_id == contributor.id,
                        Submission.item_id.in_(chunk),
                    )
                )
            )
            released.update(
                session.scalars(
                    select(Lease.item_id).where(
                        Lease.contributor_id == contributor.id,
                        Lease.item_id.in_(chunk),
                        Lease.released_at.is_not(None),
                        Lease.released_at > now - timedelta(minutes=settings.lease_minutes),
                        or_(Lease.release_reason.is_(None), Lease.release_reason != "expired"),
                    )
                )
            )
            held.update(
                session.scalars(
                    select(Lease.item_id).where(
                        Lease.contributor_id == contributor.id,
                        Lease.item_id.in_(chunk),
                        Lease.submitted_at.is_(None),
                        Lease.released_at.is_(None),
                        Lease.expires_at > now,
                    )
                )
            )
    rows = [
        item
        for item in candidates
        if item.id not in submitted and item.id not in released and item.id not in held
    ]
    live_bank = session.scalar(
        select(Item.id).where(
            Item.is_hidden_test.is_(True),
            Item.retired_at.is_(None),
            Item.calibration_bank_id.is_not(None),
        )
    )
    if live_bank is None:
        return rows
    return [item for item in rows if item.calibration_bank_id or not is_burned_public_item(item.text)]


def _pick_balanced(items: list[Item]) -> Item:
    """Choose a kind uniformly, then an item of that kind.

    A pool that is mostly references would otherwise almost never serve a
    statistic. Interests are already applied; this only rebalances kinds.
    """
    grouped: dict[str, list[Item]] = {}
    for item in items:
        grouped.setdefault(item.kind, []).append(item)
    kind = random.choice(list(grouped))
    return random.choice(grouped[kind])


def _active_leases(session: Session, item_id: str, now: datetime) -> int:
    return int(
        session.scalar(
            select(func.count())
            .select_from(Lease)
            .where(
                Lease.item_id == item_id,
                Lease.submitted_at.is_(None),
                Lease.released_at.is_(None),
                Lease.expires_at > now,
            )
        )
        or 0
    )


def _eligible_filters(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
    assignment_filter=None,
) -> list:
    """SQL filters for an assignable public item. Lease pressure is one grouped query."""
    busy = (
        select(Lease.item_id)
        .where(
            Lease.submitted_at.is_(None),
            Lease.released_at.is_(None),
            Lease.expires_at > now,
        )
        .group_by(Lease.item_id)
        .having(func.count() >= settings.max_leases_per_item)
    )
    filters = [
        Paper.public.is_(True),
        Item.is_hidden_test.is_(False),
        Item.confirmed_at.is_(None),
        Item.retired_at.is_(None),
        ~recently_released_lease_exists(contributor.id, Item.id, settings, now),
        ~held_open_lease_exists(contributor.id, Item.id, now),
        Item.id.not_in(busy),
        ~blocking_submission_exists(contributor.id, Item.id),
    ]
    fields = list(contributor.fields or [])
    if fields and ANY not in fields:
        filters.append(Paper.field.in_(fields))
    kinds = _stored_kinds(contributor)
    if kinds:
        filters.append(Item.kind.in_(kinds))
    if contributor.recency == "older":
        filters.append(or_(Paper.year.is_(None), Paper.year < settings.recency_cutoff_year))
    elif contributor.recency == "newer":
        filters.append(or_(Paper.year.is_(None), Paper.year >= settings.recency_cutoff_year))
    filters.extend(paper_filter_clauses(Paper, assignment_filter))
    return filters


def _assignment_scope(contributor: Contributor) -> tuple[list[str] | None, list[str] | None]:
    fields = [field for field in (contributor.fields or []) if field in FIELDS]
    field_filter = None if (not fields or ANY in (contributor.fields or [])) else fields
    if contributor.recency == "older":
        eras: list[str] | None = ["older", "unknown"]
    elif contributor.recency == "newer":
        eras = ["newer", "unknown"]
    else:
        eras = None
    return field_filter, eras


def _choose_item_on_paper(
    session: Session,
    paper: Paper,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
    assignment_filter=None,
) -> Item | None:
    from publicpapers.discovery import DISCOVERY_KINDS

    if not row_matches_filter(paper, assignment_filter):
        return None
    # A newly opened paper can carry discovery units. Those stay on the
    # discovery_rate branch and are not confirmation work.
    filters = [
        *_eligible_filters(session, contributor, settings, now, assignment_filter),
        Item.paper_id == paper.id,
        Item.kind.not_in(DISCOVERY_KINDS),
    ]
    from publicpapers.item_quality import item_is_complete

    candidates = [
        item
        for item in session.scalars(select(Item).join(Paper, Paper.id == Item.paper_id).where(*filters))
        if item_is_complete(item)
    ]
    items = _assignable_items(session, candidates, contributor, settings, now)
    if not items:
        return None
    return _pick_balanced(items)


_FRONTIER_ITEM_CAP = 500
_BACKLOG_CORPUS_OPEN_RATE = 0.05
_COHORT_SIZE_DEFAULT = 25
_COHORT_SIZE_MAX = 500
_IN_CHUNK = 400
PAPER_COUNTABLE_EXCLUDED_KINDS = (
    "metadata_check",
    "question_extraction",
    "discovery",
    "reproduction",
)
# Unconfirmed items with this many other-account touches are still treated as
# in progress. Heavier counts wait behind unchecked items so a disputed item
# cannot starve the rest of the cohort.
_ACTIVE_TOUCH_MAX = 6


def _clamped_rate(value: float) -> float:
    return min(1.0, max(0.0, float(value)))


def _frontier_size(settings: Settings) -> int:
    return max(1, min(_COHORT_SIZE_MAX, int(settings.active_frontier_size or _COHORT_SIZE_DEFAULT)))


def _id_chunks(values: list[str], size: int = _IN_CHUNK):
    for index in range(0, len(values), size):
        yield values[index : index + size]


def _unconfirmed_backlog_exists(session: Session) -> bool:
    """True when at least one public paper is still unconfirmed. LIMIT 1, no scan of items."""
    row = session.scalar(
        select(Paper.id)
        .where(
            Paper.public.is_(True),
            Paper.source != "calibration",
            Paper.confirmed_at.is_(None),
        )
        .limit(1)
    )
    return row is not None


def paper_ready_to_confirm(items: list[Item]) -> bool:
    """True when every live countable item is confirmed, or none remain.

    Hidden tests, retired items, metadata checks, question extraction,
    discovery, and reproduction do not count. A paper with no live countable
    items confirms only when at least one countable item, including a retired
    one, is already confirmed. Excluded-kind confirmations alone do not
    finish the paper.
    """
    live = [
        item
        for item in items
        if not item.is_hidden_test
        and item.retired_at is None
        and item.kind not in PAPER_COUNTABLE_EXCLUDED_KINDS
    ]
    if live:
        return all(item.confirmed_at is not None for item in live)
    return any(
        item.confirmed_at is not None
        and not item.is_hidden_test
        and item.kind not in PAPER_COUNTABLE_EXCLUDED_KINDS
        for item in items
    )


def _effective_corpus_open_rate(session: Session, settings: Settings) -> float:
    """Open new corpus papers slowly while unconfirmed papers remain."""
    rate = _clamped_rate(settings.corpus_open_rate)
    if rate <= 0:
        return 0.0
    if _unconfirmed_backlog_exists(session):
        return min(rate, _BACKLOG_CORPUS_OPEN_RATE)
    return rate


def _paper_matches_preferences(
    paper: Paper,
    contributor: Contributor,
    settings: Settings,
    assignment_filter=None,
) -> bool:
    fields = list(contributor.fields or [])
    if fields and ANY not in fields and paper.field not in fields:
        return False
    if paper.year is not None:
        if contributor.recency == "older" and paper.year >= settings.recency_cutoff_year:
            return False
        if contributor.recency == "newer" and paper.year < settings.recency_cutoff_year:
            return False
    return row_matches_filter(paper, assignment_filter)


def _open_paper_progress(session: Session) -> dict[str, tuple[float, int, int, int, int]]:
    """Confirmed share, live touches, confirmed count, open count, and open non-references.

    Both aggregates join the opened `papers` table. They do not read
    `corpus_papers`. Hidden tests and retired items stay out of the counts.
    Open-item counts are one GROUP BY with FILTER/CASE, not a per-study loop.
    """
    item_rows = session.execute(
        select(
            Item.paper_id,
            func.count(),
            func.count().filter(Item.confirmed_at.is_not(None)),
            func.count().filter(Item.confirmed_at.is_(None)),
            func.count().filter(and_(Item.confirmed_at.is_(None), Item.kind != "reference")),
        )
        .join(Paper, Paper.id == Item.paper_id)
        .where(
            Paper.public.is_(True),
            Paper.confirmed_at.is_(None),
            Paper.source != "calibration",
            Item.is_hidden_test.is_(False),
            Item.retired_at.is_(None),
        )
        .group_by(Item.paper_id)
    ).all()
    touch_rows = session.execute(
        select(Item.paper_id, func.count())
        .join(Submission, Submission.item_id == Item.id)
        .join(Paper, Paper.id == Item.paper_id)
        .where(
            Paper.public.is_(True),
            Paper.confirmed_at.is_(None),
            Paper.source != "calibration",
            Item.is_hidden_test.is_(False),
            Submission.voided_at.is_(None),
        )
        .group_by(Item.paper_id)
    ).all()
    touches = {paper_id: int(count or 0) for paper_id, count in touch_rows}
    progress: dict[str, tuple[float, int, int, int, int]] = {}
    for paper_id, total, confirmed, open_n, open_nonref in item_rows:
        total_n = int(total or 0)
        confirmed_n = int(confirmed or 0)
        open_count = int(open_n or 0)
        share = (confirmed_n / total_n) if total_n else 0.0
        progress[paper_id] = (
            share,
            touches.get(paper_id, 0),
            confirmed_n,
            open_count,
            int(open_nonref or 0),
        )
    return progress


_unprocessable_cache_guard = threading.Lock()
_unprocessable_cache: dict[int, tuple[float, dict[str, str]]] = {}


def reset_frontier_cache() -> None:
    """Drop cached cohort ids. Tests call this between cases."""
    with _frontier_cache_guard:
        _frontier_cache.clear()
        _frontier_fill_locks.clear()
    with _unprocessable_cache_guard:
        _unprocessable_cache.clear()


def _frontier_cache_ttl_seconds(settings: Settings) -> float:
    raw = getattr(settings, "frontier_cache_ttl_seconds", 60.0)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 60.0


def _frontier_cache_key(session: Session, settings: Settings) -> tuple[int, int]:
    bind = session.get_bind()
    return (id(bind) if bind is not None else 0, _frontier_size(settings))


def _cached_frontier_ids(key: tuple[int, int], now: float) -> list[str] | None:
    cached = _frontier_cache.get(key)
    if cached is None or cached[0] <= now:
        return None
    return list(cached[1])


def _blocked_cannot_process_items():
    """Items two or more accounts released as cannot_process."""
    return (
        select(Lease.item_id)
        .where(Lease.release_reason == "cannot_process")
        .group_by(Lease.item_id)
        .having(func.count(func.distinct(Lease.contributor_id)) >= 2)
    )


def _unprocessable_reference_filter():
    """Open references that two accounts could not process and nobody has submitted."""
    live = exists(
        select(Submission.id).where(
            Submission.item_id == Item.id,
            Submission.voided_at.is_(None),
        )
    )
    return and_(
        Item.kind == "reference",
        Item.confirmed_at.is_(None),
        Item.retired_at.is_(None),
        Item.is_hidden_test.is_(False),
        Item.id.in_(_blocked_cannot_process_items()),
        ~live,
    )


def _load_unprocessable_references(session: Session) -> dict[str, str]:
    """Unprocessable reference ids mapped to their study."""
    rows = session.execute(
        select(Item.id, Item.paper_id).where(_unprocessable_reference_filter())
    ).all()
    return {item_id: paper_id for item_id, paper_id in rows}


def _unprocessable_references(
    session: Session,
    settings: Settings | None = None,
) -> dict[str, str]:
    """Blocked references, reused for the same TTL as the cohort ranking.

    The grouped cannot_process scan is cheap once, but repeating it on every
    assignment adds tens to hundreds of milliseconds. A value of 0 or less
    skips the cache. Callers only read the returned mapping.
    """
    ttl = _frontier_cache_ttl_seconds(settings) if settings is not None else 0.0
    if ttl <= 0:
        return _load_unprocessable_references(session)
    bind = session.get_bind()
    key = id(bind) if bind is not None else 0
    now = time.monotonic()
    with _unprocessable_cache_guard:
        cached = _unprocessable_cache.get(key)
        if cached is not None and cached[0] > now:
            return cached[1]
    loaded = _load_unprocessable_references(session)
    with _unprocessable_cache_guard:
        _unprocessable_cache[key] = (time.monotonic() + ttl, loaded)
    return loaded


def _unprocessable_reference_counts(
    session: Session,
    paper_ids: list[str] | None = None,
    settings: Settings | None = None,
) -> dict[str, int]:
    """Per-study counts of references the near-complete boost must ignore."""
    blocked = _unprocessable_references(session, settings)
    if paper_ids is not None and not paper_ids:
        return {}
    wanted = None if paper_ids is None else set(paper_ids)
    counts: dict[str, int] = {}
    for paper_id in blocked.values():
        if wanted is not None and paper_id not in wanted:
            continue
        counts[paper_id] = counts.get(paper_id, 0) + 1
    return counts


def _unprocessable_reference_ids(
    session: Session,
    item_ids: list[str],
    settings: Settings | None = None,
) -> set[str]:
    if not item_ids:
        return set()
    blocked = _unprocessable_references(session, settings)
    return {item_id for item_id in item_ids if item_id in blocked}


def _paper_open_counts(
    session: Session,
    paper_ids: list[str],
    settings: Settings | None = None,
) -> dict[str, tuple[int, int]]:
    """Processable open-item and open non-reference counts for the given studies.

    One GROUP BY over the candidate paper ids. Hidden tests and retired items
    stay out. References that two accounts marked cannot_process, with no live
    submission, are left out of the open-item count used for ranking.
    """
    counts: dict[str, tuple[int, int]] = {paper_id: (0, 0) for paper_id in paper_ids}
    if not paper_ids:
        return counts
    blocked = _unprocessable_reference_counts(session, paper_ids, settings)
    for chunk in _id_chunks(paper_ids):
        rows = session.execute(
            select(
                Item.paper_id,
                func.count().filter(Item.confirmed_at.is_(None)),
                func.count().filter(and_(Item.confirmed_at.is_(None), Item.kind != "reference")),
            )
            .where(
                Item.paper_id.in_(chunk),
                Item.is_hidden_test.is_(False),
                Item.retired_at.is_(None),
            )
            .group_by(Item.paper_id)
        ).all()
        for paper_id, open_n, open_nonref in rows:
            ranking_open = max(0, int(open_n or 0) - blocked.get(paper_id, 0))
            counts[paper_id] = (ranking_open, int(open_nonref or 0))
    return counts


def _compute_active_cohort_paper_ids(session: Session, settings: Settings) -> list[str]:
    """The server-selected working cohort of open, partially checked papers.

    Studies whose non-reference items are already confirmed come first, then
    studies closest to full confirmation by remaining open items. Confirmed
    share and live touches break ties. Keep the top `active_frontier_size`
    papers that still have an open item.
    """
    progress = _open_paper_progress(session)
    blocked = _unprocessable_reference_counts(session, settings=settings)
    ranked = [
        paper_id
        for paper_id, (_share, touches, _confirmed, open_n, _open_nonref) in progress.items()
        if touches > 0 and open_n > 0
    ]

    def _ranking_open(paper_id: str) -> int:
        return max(0, progress[paper_id][3] - blocked.get(paper_id, 0))

    def _near_complete(paper_id: str) -> bool:
        return progress[paper_id][4] == 0 and _ranking_open(paper_id) > 0

    ranked.sort(
        key=lambda paper_id: (
            0 if _near_complete(paper_id) else 1,
            _ranking_open(paper_id) if _ranking_open(paper_id) > 0 else progress[paper_id][3],
            -progress[paper_id][0],
            -progress[paper_id][1],
            -progress[paper_id][2],
        )
    )
    return ranked[: _frontier_size(settings)]


def _active_cohort_paper_ids(session: Session, settings: Settings) -> list[str]:
    """Cohort ids from the stored frontier table. Assignment does not rank live."""
    from publicpapers.frontier import read_frontier_paper_ids

    size = _frontier_size(settings)
    return read_frontier_paper_ids(session, settings, limit=max(size, 1) if size else 1)


def _papers_for_ids(session: Session, paper_ids: list[str]) -> list[Paper]:
    papers: list[Paper] = []
    if not paper_ids:
        return papers
    for chunk in _id_chunks(paper_ids):
        papers.extend(
            session.scalars(
                select(Paper)
                .where(
                    Paper.id.in_(chunk),
                    Paper.public.is_(True),
                    Paper.confirmed_at.is_(None),
                    Paper.source != "calibration",
                )
                .limit(len(chunk))
            )
        )
    return papers


def _active_frontier_papers(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    assignment_filter=None,
) -> list[Paper]:
    """Cohort papers this account's field and recency preferences can still use."""
    paper_ids = _active_cohort_paper_ids(session, settings)
    if not paper_ids:
        return []
    eligible = [
        paper
        for paper in _papers_for_ids(session, paper_ids)
        if _paper_matches_preferences(paper, contributor, settings, assignment_filter)
    ]
    random.shuffle(eligible)
    return eligible


def _iter_frontier_cohorts(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    assignment_filter=None,
):
    """Yield finish-first cohorts of stored frontier papers.

    The first cohort is the closest matching papers. Later cohorts continue
    down the stored frontier when this contributor has already finished the
    earlier ones. Each read stays inside the stored table.
    """
    from publicpapers.frontier import read_frontier_band

    size = _frontier_size(settings)
    page = 64
    scan_cap = frontier_table_limit(settings)
    scanned = 0
    for band in range(4):
        if scanned >= scan_cap:
            break
        offset = 0
        cohort: list[Paper] = []
        while scanned < scan_cap:
            paper_ids = read_frontier_band(
                session,
                settings,
                band,
                limit=min(page, scan_cap - scanned),
                offset=offset,
            )
            if not paper_ids:
                break
            scanned += len(paper_ids)
            offset += len(paper_ids)
            by_id = {
                paper.id: paper
                for paper in _papers_for_ids(session, paper_ids)
                if _paper_matches_preferences(paper, contributor, settings, assignment_filter)
            }
            for paper_id in paper_ids:
                paper = by_id.get(paper_id)
                if paper is None:
                    continue
                cohort.append(paper)
                if len(cohort) >= size:
                    random.shuffle(cohort)
                    yield band, cohort, scanned
                    cohort = []
        if cohort:
            random.shuffle(cohort)
            yield band, cohort, scanned


def frontier_table_limit(settings: Settings) -> int:
    from publicpapers.frontier import frontier_table_size

    return frontier_table_size(settings)


def _other_touch_counts(
    session: Session,
    item_ids: list[str],
    contributor_id: str,
) -> dict[str, int]:
    if not item_ids:
        return {}
    counts: dict[str, int] = {}
    for chunk in _id_chunks(item_ids):
        rows = session.execute(
            select(Submission.item_id, func.count())
            .where(
                Submission.item_id.in_(chunk),
                Submission.voided_at.is_(None),
                Submission.contributor_id != contributor_id,
            )
            .group_by(Submission.item_id)
            .limit(len(chunk))
        ).all()
        for item_id, count in rows:
            counts[item_id] = int(count or 0)
    return counts


def _contributor_recent_model_family(session: Session, contributor_id: str) -> str | None:
    """Most recent non-voided model family, or None when it is missing or unspecified."""
    model = session.scalar(
        select(Submission.model)
        .where(
            Submission.contributor_id == contributor_id,
            Submission.voided_at.is_(None),
        )
        .order_by(Submission.created_at.desc(), Submission.id.desc())
        .limit(1)
    )
    if not model:
        return None
    family, _label = normalize_model_family(model)
    if family == "unspecified":
        return None
    return family


def _item_model_families(session: Session, item_ids: list[str]) -> dict[str, set[str]]:
    """Normalized non-unspecified families on each item. One batched IN query per chunk."""
    families: dict[str, set[str]] = {item_id: set() for item_id in item_ids}
    if not item_ids:
        return families
    for chunk in _id_chunks(item_ids):
        rows = session.execute(
            select(Submission.item_id, Submission.model).where(
                Submission.item_id.in_(chunk),
                Submission.voided_at.is_(None),
            )
        ).all()
        for item_id, model in rows:
            family, _label = normalize_model_family(model)
            if family != "unspecified":
                families.setdefault(item_id, set()).add(family)
    return families


def _assignable_items(
    session: Session,
    items: list[Item],
    contributor: Contributor,
    settings: Settings,
    now: datetime,
) -> list[Item]:
    """Filter a bounded item list without one query per row."""
    if not items:
        return []
    item_ids = [item.id for item in items]
    submitted: set[str] = set()
    released: set[str] = set()
    held: set[str] = set()
    lease_counts: dict[str, int] = {}
    submitted.update(blocking_submitted_item_ids(session, contributor.id, item_ids))
    for chunk in _id_chunks(item_ids):
        released.update(
            session.scalars(
                select(Lease.item_id).where(
                    Lease.contributor_id == contributor.id,
                    Lease.item_id.in_(chunk),
                    Lease.released_at.is_not(None),
                    Lease.released_at > now - timedelta(minutes=settings.lease_minutes),
                    or_(Lease.release_reason.is_(None), Lease.release_reason != "expired"),
                )
            )
        )
        held.update(
            session.scalars(
                select(Lease.item_id).where(
                    Lease.contributor_id == contributor.id,
                    Lease.item_id.in_(chunk),
                    Lease.submitted_at.is_(None),
                    Lease.released_at.is_(None),
                    Lease.expires_at > now,
                )
            )
        )
        for item_id, count in session.execute(
            select(Lease.item_id, func.count())
            .where(
                Lease.item_id.in_(chunk),
                Lease.submitted_at.is_(None),
                Lease.released_at.is_(None),
                Lease.expires_at > now,
            )
            .group_by(Lease.item_id)
        ):
            lease_counts[item_id] = int(count or 0)
    blocked = suggester_blocked_item_ids(session, contributor.id)
    voted = voted_check_item_ids(session, contributor.id)
    assignable: list[Item] = []
    for item in items:
        if item.id in submitted or item.id in released or item.id in held or item.id in blocked:
            continue
        if item.confirmed_at is not None and not item.is_hidden_test:
            continue
        if item.kind == METADATA_CHECK_KIND and item.id in voted:
            continue
        if lease_counts.get(item.id, 0) >= settings.max_leases_per_item:
            continue
        assignable.append(item)
    return assignable


def _choose_frontier_item(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
    assignment_filter=None,
) -> Item | None:
    """Pick at random among eligible items in the active working cohort.

    Unconfirmed items that already have 1 to 6 touches stay ahead of unchecked
    items, so a result waiting on weight or a second model family can finish.
    When this account has a known model family, items that still lack that
    family are served first, with more existing touches ahead of a single
    touch. Choice inside a bucket stays random by kind, then by item.
    """
    from publicpapers.frontier import (
        frontier_table_ready,
        read_frontier_candidates_for_papers,
        read_frontier_remaining,
    )

    if not frontier_table_ready(session, settings):
        session.info["assignment_fallback_reason"] = "frontier_not_ready"
        return None
    family = _contributor_recent_model_family(session, contributor.id)
    kinds = _stored_kinds(contributor)
    saw_papers = False
    saw_candidates = False
    depth = 0
    for band, band_papers, depth in _iter_frontier_cohorts(
        session, contributor, settings, assignment_filter
    ):
        saw_papers = True
        session.info["assignment_depth"] = depth
        candidates = read_frontier_candidates_for_papers(
            session,
            settings,
            [paper.id for paper in band_papers],
            kinds=kinds or None,
            contributor_id=contributor.id,
        )
        if not candidates:
            continue
        saw_candidates = True
        wanted = list(candidates)
        items = list(
            session.scalars(select(Item).where(Item.id.in_([row.item_id for row in wanted])))
        )
        by_id = {item.id: item for item in items}
        assignable = _assignable_items(
            session,
            [by_id[row.item_id] for row in wanted if row.item_id in by_id],
            contributor,
            settings,
            now,
        )
        if not assignable:
            continue
        meta = {row.item_id: row for row in wanted}
        remaining = read_frontier_remaining(session, list({item.paper_id for item in assignable}))
        blocked_ids = _blocked_candidate_references(session, [item.id for item in assignable])

        def _finish_tier(item: Item) -> tuple[int, float]:
            left, open_n, open_nonref = remaining.get(item.paper_id, (1.0, 1, 1))
            near = open_nonref == 0 and open_n > 0
            return (0 if near else 1, left)

        def _closest(bucket: list[Item]) -> list[Item]:
            if not bucket:
                return []
            best = min(_finish_tier(item) for item in bucket)
            focused = [item for item in bucket if _finish_tier(item) == best]
            if best[0] == 0:
                references = [
                    item
                    for item in focused
                    if item.kind == "reference" and item.id not in blocked_ids
                ]
                if references:
                    return references
            return focused

        missing_high: list[Item] = []
        missing_low: list[Item] = []
        overlapping: list[Item] = []
        unchecked: list[Item] = []
        remainder: list[Item] = []
        near_complete_unchecked: list[Item] = []
        for item in assignable:
            stored = meta.get(item.id)
            touches = int(stored.other_touches or 0) if stored is not None else 0
            families = set((stored.families or "").split(",")) - {""} if stored is not None else set()
            if touches == 0:
                _left, open_n, open_nonref = remaining.get(item.paper_id, (1.0, 1, 1))
                if open_nonref == 0 and open_n > 0 and item.id not in blocked_ids:
                    near_complete_unchecked.append(item)
                unchecked.append(item)
                continue
            if touches > _ACTIVE_TOUCH_MAX:
                remainder.append(item)
                continue
            overlapping.append(item)
            if family and family not in families:
                if touches >= 2:
                    missing_high.append(item)
                else:
                    missing_low.append(item)
        buckets = (near_complete_unchecked, missing_high, missing_low, overlapping, unchecked, remainder)
        for bucket in buckets:
            chosen = _closest(bucket)
            if chosen:
                picked = _pick_balanced(chosen)
                stored = meta.get(picked.id)
                session.info["assignment_path"] = "frontier"
                session.info["assignment_band"] = int(stored.band) if stored is not None else band
                session.info["assignment_depth"] = depth
                session.info["assignment_fallback_reason"] = ""
                return picked
    session.info["assignment_depth"] = depth
    if not saw_papers:
        session.info["assignment_fallback_reason"] = "no_matching_papers"
    elif saw_candidates:
        session.info["assignment_fallback_reason"] = "none_assignable"
    else:
        session.info["assignment_fallback_reason"] = "no_candidates"
    return None


def _blocked_candidate_references(session: Session, item_ids: list[str]) -> set[str]:
    """References in this candidate set that two accounts could not process."""
    if not item_ids:
        return set()
    rows = session.execute(
        select(Lease.item_id)
        .where(
            Lease.item_id.in_(item_ids),
            Lease.release_reason == "cannot_process",
        )
        .group_by(Lease.item_id)
        .having(func.count(func.distinct(Lease.contributor_id)) >= 2)
    )
    return {item_id for item_id, in rows}


def _assign_public_item(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
    assignment_filter=None,
) -> Item:
    """Serve an open item, or parse a corpus paper when none is eligible.

    The corpus probe is an index range on sample_key. Parsing happens only
    for the paper this assignment opens.
    """
    from publicpapers.frontier import open_paper_cap_reached

    pool_item = None
    # Random probes can miss a non-empty pool once. Try a second draw before
    # telling the client that nothing is available.
    for _attempt in range(2):
        try:
            pool_item = _choose_public_item(session, contributor, settings, now, assignment_filter)
            break
        except ApiError as exc:
            if exc.code != "no_items":
                raise
            pool_item = None
    # Open a corpus paper only when this account has no eligible open item.
    # A remaining cohort or pool item stays ahead of a fresh parse.
    # The cap uses the stored in-progress count and stays off unless configured.
    should_open = pool_item is None and not open_paper_cap_reached(session, settings)
    if should_open:
        from publicpapers.corpus.materialize import materialize_one

        fields, eras = _assignment_scope(contributor)
        for _ in range(3):
            # A missing snapshot is fetched here. Keep that fetch short so a
            # slow host cannot hold the assignment for the client's 30s budget.
            paper = materialize_one(
                session,
                settings,
                fields=fields,
                eras=eras,
                fetch_timeout=5.0,
                assignment_filter=assignment_filter,
            )
            if paper is None:
                break
            item = _choose_item_on_paper(session, paper, contributor, settings, now, assignment_filter)
            if item is not None:
                return item
    if pool_item is not None:
        return pool_item
    raise ApiError(
        404,
        "no_items",
        "No item is available for these preferences. Broaden fields, recency, or kinds, or retry later.",
    )


def _limit_assignment_statements(session: Session) -> None:
    """Stop a bad plan or a lock wait from holding the request open.

    The corpus backfill writes in bulk on the same database. Postgres will
    cancel a statement or a lock wait instead of letting it run for half a
    minute. SQLite has no statement timeout.
    """
    bind = session.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    session.execute(text("SET LOCAL statement_timeout = '5000'"))
    session.execute(text("SET LOCAL lock_timeout = '2000'"))


def _assignment_filters(
    contributor: Contributor,
    settings: Settings,
    *,
    kind: str | None = None,
    assignment_filter=None,
) -> list:
    """Filters a sample_key probe can use without a NOT IN over the whole pool."""
    filters = [
        Paper.public.is_(True),
        Item.is_hidden_test.is_(False),
        Item.confirmed_at.is_(None),
        Item.retired_at.is_(None),
        Item.sample_key.is_not(None),
    ]
    fields = list(contributor.fields or [])
    if fields and ANY not in fields:
        if kind == METADATA_CHECK_KIND:
            # A wrong_field check is about the proposed field. People who
            # prefer that field must be able to see it, not only people who
            # prefer the field the paper is leaving.
            proposed = select(MetadataSuggestion.check_item_id).where(
                MetadataSuggestion.status == "open",
                MetadataSuggestion.kind == "wrong_field",
                MetadataSuggestion.proposed_value.in_(fields),
                MetadataSuggestion.check_item_id.is_not(None),
            )
            filters.append(or_(Paper.field.in_(fields), Item.id.in_(proposed)))
        else:
            filters.append(Paper.field.in_(fields))
    kinds = _stored_kinds(contributor)
    # A metadata check is not a statistic, table, or reference. A preference
    # for those kinds must not hide it, or one open check never surfaces
    # behind the rest of the pool.
    if kinds and kind != METADATA_CHECK_KIND:
        filters.append(Item.kind.in_(kinds))
    if contributor.recency == "older":
        filters.append(or_(Paper.year.is_(None), Paper.year < settings.recency_cutoff_year))
    elif contributor.recency == "newer":
        filters.append(or_(Paper.year.is_(None), Paper.year >= settings.recency_cutoff_year))
    filters.extend(paper_filter_clauses(Paper, assignment_filter))
    return filters


def _item_is_assignable(
    session: Session,
    item: Item,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
) -> bool:
    from publicpapers.item_quality import item_is_complete

    if not item_is_complete(item):
        return False
    if item.confirmed_at is not None and not item.is_hidden_test:
        return False
    if item.id in blocking_submitted_item_ids(session, contributor.id, [item.id]):
        return False
    if item.id in suggester_blocked_item_ids(session, contributor.id):
        return False
    if item.kind == METADATA_CHECK_KIND and item.id in voted_check_item_ids(session, contributor.id):
        return False
    released = session.scalar(
        select(Lease.id).where(
            Lease.contributor_id == contributor.id,
            Lease.item_id == item.id,
            Lease.released_at.is_not(None),
            Lease.released_at > now - timedelta(minutes=settings.lease_minutes),
            or_(Lease.release_reason.is_(None), Lease.release_reason != "expired"),
        )
    )
    if released is not None:
        return False
    held = session.scalar(
        select(Lease.id).where(
            Lease.contributor_id == contributor.id,
            Lease.item_id == item.id,
            Lease.submitted_at.is_(None),
            Lease.released_at.is_(None),
            Lease.expires_at > now,
        )
    )
    if held is not None:
        return False
    return _active_leases(session, item.id, now) < settings.max_leases_per_item


def _sample_candidates(session: Session, filters: list, kind: str, limit: int) -> list[Item]:
    probe = random.randrange(1, 2_147_483_647)
    base = (
        select(Item)
        .join(Paper, Paper.id == Item.paper_id)
        .where(*filters, Item.kind == kind)
    )
    rows = list(
        session.scalars(base.where(Item.sample_key >= probe).order_by(Item.sample_key).limit(limit))
    )
    if len(rows) < limit:
        rows.extend(
            session.scalars(
                base.where(Item.sample_key < probe).order_by(Item.sample_key).limit(limit - len(rows))
            )
        )
    return rows


def _probe_public_item(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
    kind: str,
    assignment_filter=None,
) -> Item | None:
    """A few indexed probes, then one short fallback. Never OFFSET the pool.

    Each probe is LIMIT 1 on (kind, sample_key). Eligibility (already
    submitted, just released, or at the lease cap) is checked on that row.
    When those misses are common the fallback reads at most 32 candidates.
    """
    filters = _assignment_filters(contributor, settings, kind=kind, assignment_filter=assignment_filter)
    for _ in range(8):
        rows = _sample_candidates(session, filters, kind, 1)
        if not rows:
            break
        if _item_is_assignable(session, rows[0], contributor, settings, now):
            return rows[0]
    for row in _sample_candidates(session, filters, kind, 32):
        if _item_is_assignable(session, row, contributor, settings, now):
            return row
    # Items created before sample_key existed are still one selectable kind.
    loose = [clause for clause in filters if "sample_key" not in str(clause)]
    for row in session.scalars(
        select(Item).join(Paper, Paper.id == Item.paper_id).where(*loose, Item.kind == kind).limit(32)
    ):
        if _item_is_assignable(session, row, contributor, settings, now):
            return row
    return None


def _choose_public_item(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
    assignment_filter=None,
) -> Item:
    """Pick a kind uniformly, then one eligible row of that kind.

    Kinds the account did not ask for are not probed. An empty kind is skipped,
    so each kind that still has a row is equally likely.
    """
    from publicpapers.frontier import open_paper_cap_reached, should_try_frontier

    kinds = _stored_kinds(contributor) or list(ITEM_KINDS)
    cap_reached = open_paper_cap_reached(session, settings)
    # One open metadata check must not wait behind tens of thousands of
    # ordinary items, and a corpus open must not replace it.
    meta = None
    if not cap_reached:
        meta = _probe_public_item(session, contributor, settings, now, METADATA_CHECK_KIND, assignment_filter)
        if meta is not None and random.random() < 0.5:
            session.info["assignment_path"] = "metadata"
            session.info["assignment_fallback_reason"] = ""
            return meta
    citation_rate = _clamped_rate(getattr(settings, "citation_assignment_rate", 0.0))
    if not cap_reached and citation_rate > 0 and random.random() < citation_rate:
        from publicpapers.citations import choose_citation_priority_item

        citing_item = choose_citation_priority_item(
            session, contributor, settings, now, assignment_filter
        )
        if citing_item is not None:
            session.info["assignment_path"] = "citation"
            session.info["assignment_fallback_reason"] = ""
            return citing_item
    tried_frontier = should_try_frontier(settings) or cap_reached
    if tried_frontier:
        frontier_item = _choose_frontier_item(session, contributor, settings, now, assignment_filter)
        if frontier_item is not None:
            return frontier_item
        if cap_reached:
            raise ApiError(
                404,
                "no_items",
                "No item is available for these preferences. Broaden fields, recency, or kinds, or retry later.",
            )
    found: dict[str, Item] = {}
    for kind in kinds:
        item = _probe_public_item(session, contributor, settings, now, kind, assignment_filter)
        if item is not None:
            found[kind] = item
    if meta is not None:
        found[METADATA_CHECK_KIND] = meta
    if not found:
        raise ApiError(
        404,
        "no_items",
        "No item is available for these preferences. Broaden fields, recency, or kinds, or retry later.",
    )
    kind = random.choice(list(found))
    if tried_frontier:
        session.info["assignment_path"] = "fallback"
        session.info.setdefault("assignment_fallback_reason", "frontier_miss")
    else:
        session.info["assignment_path"] = "random"
        session.info["assignment_fallback_reason"] = "random_share"
    session.info["assignment_band"] = ""
    return found[kind]


def item_lookup(
    session: Session,
    item_id: str,
    *,
    client=None,
    refresh_notices: bool = False,
) -> dict:
    """Field and kind for one item. This does not create a lease.

    ``item_id`` may be the full id or a unique prefix of at least 8
    characters. Other accounts' submissions are not included. A confirmed
    label is included only after the item is confirmed.
    """
    token = item_id.strip().lower().rstrip("/")
    if len(token) != 36 and len(token) < 8:
        raise ApiError(404, "item_not_found", "No item has that id.")
    try:
        item = resolve_by_prefix(session, Item, token, "item")
    except ApiError as exc:
        if exc.code == "ambiguous_id":
            raise ApiError(409, "ambiguous_id", f"Prefix {item_id} matches more than one item.") from exc
        raise ApiError(404, "item_not_found", "No item has that id.") from exc
    paper = session.get(Paper, item.paper_id)
    if refresh_notices and paper is not None:
        from publicpapers.notices import ensure_paper_notices

        ensure_paper_notices(session, paper, client)
    if item.retired_at is not None:
        status = "retired"
    elif item.confirmed_at is not None:
        status = "confirmed"
    else:
        status = "open"
    body = {
        "item_id": item.id,
        "paper_id": item.paper_id,
        "kind": item.kind,
        "field": None if paper is None or not paper.public else paper.field,
        "status": status,
    }
    if (
        item.confirmed_at is not None
        and not item.is_hidden_test
        and paper is not None
        and paper.public
        and item.confirmed_label
    ):
        body["confirmed_label"] = item.confirmed_label
    from publicpapers.checks.registry import nct_ids
    from publicpapers.notices import stored_notices

    scanned = item.text or ""
    abstract = getattr(paper, "abstract_text", None) if paper is not None else None
    if abstract:
        scanned = f"{scanned}\n{abstract}"
    body["nct_ids"] = nct_ids(scanned)
    body["notices"] = stored_notices(session, paper.id) if paper is not None else []
    return body


def _displayed_item_text(item: Item) -> str:
    """The snippet a bot reads. A code claim is the printed sentence, not the tags."""
    if item.kind != "code_consistency":
        return item.text
    from publicpapers.checks.code_links import plain_unit_text

    return plain_unit_text(item.text or "")


def assignment_payload(
    lease: Lease,
    item: Item,
    paper: Paper | None,
    notices: list | None = None,
    session: Session | None = None,
) -> dict:
    """Data for the bot. No answer key, DOI, or title: the snippet is the document.

    nct_ids are trial identifiers already printed in the snippet or abstract.
    notices are publisher records already stored for this paper.
    """
    from publicpapers.checks.registry import nct_ids

    text = _displayed_item_text(item)
    scanned = text
    abstract = getattr(paper, "abstract_text", None) if paper is not None else None
    if abstract:
        scanned = f"{text}\n{abstract}"
    from publicpapers.benign import assignment_benign, prior_flag_label

    prior = prior_flag_label(session, item.id) if session is not None else None
    benign = assignment_benign(item.kind, prior)
    from publicpapers.context import context_url_for

    payload = {
        "lease_id": lease.id,
        "expires_at": as_utc(lease.expires_at).isoformat(),
        "context_url": context_url_for(lease.id),
        "item": {
            "id": item.id,
            "kind": item.kind,
            "field": None if paper is None or not paper.public else paper.field,
            # The paper that contains this snippet, not the year printed inside a reference.
            "citing_paper_year": None if paper is None or not paper.public else paper.year,
            "text": text,
            "nct_ids": nct_ids(scanned),
            "notices": list(notices or []),
        },
    }
    if benign is not None:
        payload["benign_explanations"] = benign
    return payload


def _random_question_item(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
    filters: list,
) -> Item | None:
    """One eligible question, each open item equally likely.

    A sample_key window plus an alphabetical least-served field only sees the
    fields inside that window, so a large field outside the window is never
    served. The probe is one row at a random key, the same draw as other kinds.
    """
    base = select(Item).join(Paper, Paper.id == Item.paper_id).where(*filters)
    total = int(
        session.scalar(
            select(func.count()).select_from(Item).join(Paper, Paper.id == Item.paper_id).where(*filters)
        )
        or 0
    )
    if total == 0:
        return None
    # A probe that wraps to the smallest sample_key serves only that row when
    # keys occupy a small part of the range. An offset into the question pool
    # is uniform. The pool is the open question units, not the confirmation set.
    for _ in range(8):
        offset = random.randrange(total)
        row = session.scalars(base.order_by(Item.sample_key, Item.id).offset(offset).limit(1)).first()
        if row is not None and _item_is_assignable(session, row, contributor, settings, now):
            return row
    return None


def _choose_discovery_item(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
    assignment_filter=None,
) -> Item | None:
    """Reproduction first, then a lead, then a question. Random inside the account's fields."""
    from publicpapers.discovery import ensure_question_item, reproduction_blocked

    fields = [field for field in (contributor.fields or []) if field in FIELDS or field == ANY]
    for kind in ("reproduction", "discovery", "question_extraction"):
        filters = [
            Paper.public.is_(True),
            Item.kind == kind,
            Item.retired_at.is_(None),
            Item.confirmed_at.is_(None),
            Item.is_hidden_test.is_(False),
        ]
        if fields and ANY not in fields:
            filters.append(Paper.field.in_(fields))
        if contributor.recency == "older":
            filters.append(or_(Paper.year.is_(None), Paper.year < settings.recency_cutoff_year))
        elif contributor.recency == "newer":
            filters.append(or_(Paper.year.is_(None), Paper.year >= settings.recency_cutoff_year))
        filters.extend(paper_filter_clauses(Paper, assignment_filter))
        if kind == "question_extraction":
            chosen = _random_question_item(session, contributor, settings, now, filters)
            if chosen is not None:
                return chosen
            continue
        probe = random.randrange(1, 2_147_483_647)
        base = select(Item).join(Paper, Paper.id == Item.paper_id).where(*filters)
        rows = list(
            session.scalars(base.where(Item.sample_key >= probe).order_by(Item.sample_key).limit(40))
        )
        if len(rows) < 40:
            rows.extend(
                session.scalars(
                    base.where(Item.sample_key < probe).order_by(Item.sample_key).limit(40 - len(rows))
                )
            )
        if not rows:
            rows = list(session.scalars(base.where(Item.sample_key.is_(None)).limit(40)))
        random.shuffle(rows)
        assignable: list[Item] = []
        for item in rows:
            if kind == "reproduction" and reproduction_blocked(session, item, contributor):
                continue
            if _item_is_assignable(session, item, contributor, settings, now):
                assignable.append(item)
        if not assignable:
            continue
        return assignable[0]
    papers = list(
        session.scalars(
            select(Paper).where(Paper.public.is_(True), Paper.source != "calibration").limit(40)
        )
    )
    random.shuffle(papers)
    for paper in papers:
        if fields and ANY not in fields and paper.field not in fields:
            continue
        if not row_matches_filter(paper, assignment_filter):
            continue
        parts = list(
            session.execute(
                select(Item.kind, Item.text).where(
                    Item.paper_id == paper.id,
                    Item.kind.in_(ITEM_KINDS),
                )
            ).all()
        )
        from publicpapers.discovery import select_question_passage

        passage = select_question_passage([(kind, text) for kind, text in parts])
        if not passage:
            continue
        item = ensure_question_item(session, paper, passage)
        if _item_is_assignable(session, item, contributor, settings, now):
            return item
    return None


def _lease_cap(settings: Settings) -> int:
    return max(1, int(getattr(settings, "max_parallel_leases", 5) or 5))


def _raise_lease_cap(open_leases: list[Lease], cap: int) -> None:
    lease_ids = [lease.id for lease in open_leases]
    named = ", ".join(lease_ids)
    raise ApiError(
        429,
        "lease_cap",
        (
            f"This account already holds {len(open_leases)} open leases, "
            f"which is the cap of {cap}. Submit or release one before requesting another. "
            f"Open lease IDs: {named}."
        ),
        extra={
            "max_parallel_leases": cap,
            "open_lease_ids": lease_ids,
        },
    )


def list_open_leases(session: Session, contributor: Contributor, settings: Settings) -> dict:
    """Open leases held by this account. Other accounts' leases are not included."""
    from publicpapers.context import context_url_for

    now = utcnow()
    leases = _open_leases(session, contributor, now)
    item_ids = [lease.item_id for lease in leases]
    items: dict[str, Item] = {}
    if item_ids:
        # Primary-key lookup. The open-lease cap keeps this list small.
        for item in session.scalars(select(Item).where(Item.id.in_(item_ids))):
            items[item.id] = item
    open_leases = []
    for lease in leases:
        row = {
            "lease_id": lease.id,
            "item_id": lease.item_id,
            "expires_at": as_utc(lease.expires_at).isoformat(),
            "purpose": lease.purpose,
            "context_url": context_url_for(lease.id),
        }
        item = items.get(lease.item_id)
        if item is not None:
            row["item"] = {
                "id": item.id,
                "kind": item.kind,
                "text": _displayed_item_text(item),
            }
        open_leases.append(row)
    return {
        "max_parallel_leases": _lease_cap(settings),
        "open_leases": open_leases,
    }


def _choose_assignment_item(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
    assignment_filter,
) -> Item:
    hidden = _hidden_remaining(session, contributor, settings, now)
    choice: Item | None = None
    if contributor.test_total < settings.calibration_tests and hidden:
        choice = _pick_balanced(hidden)
    elif hidden and random.random() < settings.test_item_rate:
        choice = _pick_balanced(hidden)
    if choice is not None:
        session.info["assignment_path"] = "hidden_test"
        session.info["assignment_band"] = ""
        session.info["assignment_fallback_reason"] = ""
    if choice is None and settings.discovery_rate > 0 and random.random() < settings.discovery_rate:
        discovered = _choose_discovery_item(session, contributor, settings, now, assignment_filter)
        if discovered is not None:
            choice = discovered
            session.info["assignment_path"] = "discovery"
            session.info["assignment_band"] = ""
            session.info["assignment_fallback_reason"] = ""
    if choice is None:
        choice = _assign_public_item(session, contributor, settings, now, assignment_filter)
    return choice


def _resume_assignment_timeouts(session: Session) -> None:
    from publicpapers.db import WEB_IDLE_IN_TRANSACTION, apply_request_timeouts

    apply_request_timeouts(session, idle=WEB_IDLE_IN_TRANSACTION)
    _limit_assignment_statements(session)


def _choice_still_assignable(
    session: Session,
    item: Item,
    contributor: Contributor,
    settings: Settings,
    now: datetime,
) -> bool:
    from publicpapers.item_quality import item_is_complete

    if item.retired_at is not None:
        return False
    if not item_is_complete(item):
        return False
    if item.confirmed_at is not None and not item.is_hidden_test:
        return False
    if item.is_hidden_test:
        submitted = session.scalar(
            select(Submission.id).where(
                Submission.contributor_id == contributor.id,
                Submission.item_id == item.id,
            )
        )
        return submitted is None
    return _item_is_assignable(session, item, contributor, settings, now)


def assign_item(
    session: Session,
    contributor: Contributor,
    settings: Settings,
    assignment_filter=None,
) -> tuple[Lease, Item]:
    _limit_assignment_statements(session)
    now = utcnow()
    # Close expired leases and enforce the cap under a short account lock,
    # then release it before ranking or fetching a paper.
    _lock_contributor(session, contributor)
    _close_expired_leases(session, contributor, now)
    session.flush()
    open_leases = _open_leases(session, contributor, now)
    reopen = _unhanded_reopen_lease(session, contributor, now)
    if reopen is not None:
        item = session.get(Item, reopen.item_id)
        from publicpapers.item_quality import item_is_complete

        if item is not None and item.retired_at is None and item_is_complete(item):
            reopen.handed_at = now
            session.info["effective_assignment_filter"] = assignment_filter
            session.flush()
            return reopen, item
        reopen.released_at = now
        reopen.release_reason = reopen.release_reason or "cannot_process"
        session.flush()
        open_leases = _open_leases(session, contributor, now)
    cap = _lease_cap(settings)
    if len(open_leases) >= cap:
        _raise_lease_cap(open_leases, cap)
    session.commit()
    _resume_assignment_timeouts(session)
    if assignment_filter is not None and getattr(assignment_filter, "active", False):
        from publicpapers.assignment_filters import widen_assignment_filter

        assignment_filter = widen_assignment_filter(session, settings, assignment_filter)
    session.info["effective_assignment_filter"] = assignment_filter
    last_error: Exception | None = None
    for _attempt in range(8):
        choice = _choose_assignment_item(session, contributor, settings, now, assignment_filter)
        _lock_contributor(session, contributor)
        open_leases = _open_leases(session, contributor, now)
        if len(open_leases) >= cap:
            _raise_lease_cap(open_leases, cap)
        fresh = session.get(Item, choice.id)
        if fresh is None or not _choice_still_assignable(session, fresh, contributor, settings, now):
            session.commit()
            _resume_assignment_timeouts(session)
            continue
        lease = Lease(
            id=new_id(),
            contributor_id=contributor.id,
            item_id=fresh.id,
            created_at=now,
            expires_at=now + timedelta(minutes=settings.lease_minutes),
            submitted_at=None,
        )
        try:
            with session.begin_nested():
                session.add(lease)
                session.flush()
            logger.info(
                "assignment_path path=%s band=%s depth=%s reason=%s kind=%s",
                session.info.get("assignment_path", ""),
                session.info.get("assignment_band", ""),
                session.info.get("assignment_depth", ""),
                session.info.get("assignment_fallback_reason", ""),
                fresh.kind,
            )
            return lease, fresh
        except IntegrityError as exc:
            last_error = exc
            session.expire_all()
            held = session.scalar(
                select(Lease.id).where(
                    Lease.contributor_id == contributor.id,
                    Lease.item_id == fresh.id,
                    Lease.submitted_at.is_(None),
                    Lease.released_at.is_(None),
                    Lease.expires_at > now,
                )
            )
            if held is None:
                raise
            session.commit()
            _resume_assignment_timeouts(session)
            continue
    if last_error is not None:
        raise ApiError(
            404,
            "no_items",
            "No item is available for these preferences. Broaden fields, recency, or kinds, or retry later.",
        ) from last_error
    raise ApiError(
        404,
        "no_items",
        "No item is available for these preferences. Broaden fields, recency, or kinds, or retry later.",
    )


_RELEASE_REASONS = {"skip", "cannot_process"}


def require_active_lease(
    session: Session,
    contributor: Contributor,
    lease_id: str,
) -> tuple[Lease, Item]:
    """The caller's lease, only while it is still open."""
    lease = session.get(Lease, lease_id)
    if lease is None or lease.contributor_id != contributor.id:
        raise ApiError(404, "lease_not_found", "That lease is not open for this account.")
    if lease.submitted_at is not None:
        raise ApiError(409, "lease_already_submitted", "This lease was already submitted.")
    if lease.released_at is not None:
        raise ApiError(409, "lease_already_released", "This lease was already released.")
    now = utcnow()
    if as_utc(lease.expires_at) <= now:
        raise ApiError(409, "lease_expired", "This lease has expired.")
    item = session.get(Item, lease.item_id)
    if item is None:
        raise ApiError(404, "lease_not_found", "That lease is not open for this account.")
    return lease, item


def lease_paper_context(
    session: Session,
    storage: Storage,
    contributor: Contributor,
    lease_id: str,
) -> dict:
    """Scrubbed same-paper context for the holder of an active lease."""
    from publicpapers.context import paper_context_for_lease

    lease, item = require_active_lease(session, contributor, lease_id)
    paper = session.get(Paper, item.paper_id)
    return paper_context_for_lease(session, storage, lease.id, item, paper)


def release_lease(
    session: Session,
    contributor: Contributor,
    lease_id: str,
    reason: str | None,
) -> dict:
    """End a lease without a submission so the next assignment can be a different item."""
    if reason is not None and reason not in _RELEASE_REASONS:
        raise ApiError(
            422,
            "bad_release_reason",
            "reason must be skip or cannot_process, or omitted.",
        )
    # Same order as submission: contributor first, then the lease row.
    _lock_contributor(session, contributor)
    lease = session.scalar(select(Lease).where(Lease.id == lease_id).with_for_update())
    if lease is None or lease.contributor_id != contributor.id:
        raise ApiError(404, "lease_not_found", "That lease is not open for this account.")
    if lease.submitted_at is not None:
        raise ApiError(409, "lease_already_submitted", "This lease was already submitted.")
    if lease.released_at is not None:
        raise ApiError(409, "lease_already_released", "This lease was already released.")
    now = utcnow()
    if as_utc(lease.expires_at) <= now:
        raise ApiError(409, "lease_expired", "This lease has expired.")
    item = session.get(Item, lease.item_id)
    if item is None:
        raise ApiError(404, "lease_not_found", "That lease is not open for this account.")
    lease.released_at = now
    lease.release_reason = reason
    session.flush()
    return {"released": True, "lease_id": lease.id, "reason": reason}


def _record_cluster(
    session: Session,
    storage: Storage,
    paper_id: str,
    reason: str,
    contributor_ids: set[str],
    now: datetime,
) -> None:
    key = tuple(sorted(contributor_ids))
    flags = session.scalars(select(ClusterFlag).where(ClusterFlag.paper_id == paper_id)).all()
    for flag in flags:
        if flag.reason == reason and tuple(sorted(flag.contributor_ids or [])) == key:
            return
    flag = ClusterFlag(
        id=new_id(),
        paper_id=paper_id,
        reason=reason,
        contributor_ids=list(key),
        created_at=now,
        reviewed_abuse=False,
    )
    session.add(flag)
    session.flush()
    private_log(
        session,
        storage,
        kind="cluster",
        paper_id=paper_id,
        payload={"reason": reason, "contributor_ids": list(key), "alert_id": flag.id},
    )
    if reason == "new_account_cluster":
        logger.warning(
            "admin_alert kind=new_account_cluster paper_id=%s alert_id=%s accounts=%s",
            paper_id,
            flag.id,
            ",".join(key),
        )


def reviewed_abuse_ids(flags: list[ClusterFlag]) -> set[str]:
    """Contributor ids on this paper whose cluster an admin marked reviewed abuse."""
    marked: set[str] = set()
    for flag in flags:
        if flag.reason == "new_account_cluster" and flag.reviewed_abuse:
            marked.update(flag.contributor_ids or [])
    return marked


def zeroed_contributor_ids(
    session: Session,
    storage: Storage,
    paper: Paper,
    settings: Settings,
    now: datetime,
) -> set[str]:
    # Distinct on the id only. Selecting the contributor row would include
    # contributors.fields, and Postgres json has no equality operator.
    contributor_ids = list(
        session.scalars(
            select(Contributor.id)
            .join(Submission, Submission.contributor_id == Contributor.id)
            .join(Item, Item.id == Submission.item_id)
            .where(Item.paper_id == paper.id, Item.is_hidden_test.is_(False))
            .distinct()
        )
    )
    rows = (
        session.scalars(select(Contributor).where(Contributor.id.in_(contributor_ids))).all()
        if contributor_ids
        else []
    )
    people_by_id: dict[str, Person] = {}
    for contributor in rows:
        people_by_id[contributor.id] = Person(
            contributor.id,
            account_created_at(contributor),
            as_utc(contributor.created_at),
        )
    people = list(people_by_id.values())
    fresh = new_account_cluster_ids(
        people,
        now=now,
        min_accounts=settings.cluster_min_accounts,
        new_account_age=timedelta(days=settings.new_account_days),
    )
    if fresh:
        _record_cluster(session, storage, paper.id, "new_account_cluster", fresh, now)
    for group in same_day_groups(
        people,
        window=timedelta(hours=settings.cluster_window_hours),
        min_accounts=settings.cluster_min_accounts,
    ):
        _record_cluster(session, storage, paper.id, "same_day_github", group, now)
    flags = list(session.scalars(select(ClusterFlag).where(ClusterFlag.paper_id == paper.id)))
    return reviewed_abuse_ids(flags)


def _paper_countable_items(session: Session, paper_id: str, *, live_only: bool = False) -> list[Item]:
    filters = [
        Item.paper_id == paper_id,
        Item.is_hidden_test.is_(False),
        Item.kind.not_in(PAPER_COUNTABLE_EXCLUDED_KINDS),
    ]
    if live_only:
        filters.append(Item.retired_at.is_(None))
    return list(session.scalars(select(Item).where(*filters)))


def _mark_paper_results(session: Session, paper: Paper) -> None:
    items = _paper_countable_items(session, paper.id)
    confirmed = paper.confirmed_at is not None and paper_ready_to_confirm(items)
    if not confirmed:
        paper.confirmed_at = None
    live = [item for item in items if item.retired_at is None]
    marked = live if live else [item for item in items if item.confirmed_at is not None]
    item_by_id = {item.id: item for item in marked}
    submissions = list(
        session.scalars(select(Submission).where(Submission.item_id.in_(item_by_id.keys() or {""})))
    )
    for submission in submissions:
        item = item_by_id.get(submission.item_id)
        if submission.voided_at is not None or item is None or not confirmed:
            submission.in_confirmed_result = False
            continue
        supporters = set(item.confirmed_contributor_ids or [])
        submission.in_confirmed_result = (
            consensus_fingerprint(submission) == item.confirmed_fingerprint
            and submission.contributor_id in supporters
        )


def recompute_paper(session: Session, paper: Paper, now: datetime) -> None:
    if not paper.public:
        return
    items = _paper_countable_items(session, paper.id)
    if paper_ready_to_confirm(items):
        if paper.confirmed_at is None:
            paper.confirmed_at = now
    else:
        paper.confirmed_at = None
    _mark_paper_results(session, paper)


def papers_ready_without_live_items(
    session: Session,
    *,
    after_id: str | None = None,
    limit: int | None = None,
) -> list[Paper]:
    """Public unconfirmed papers whose countable work is done or retired.

    These papers have at least one confirmed countable item and no
    unconfirmed countable live item. Remaining live items, if any, are
    excluded kinds.
    """
    confirmed_countable = (
        select(Item.paper_id)
        .where(
            Item.is_hidden_test.is_(False),
            Item.confirmed_at.is_not(None),
            Item.kind.not_in(PAPER_COUNTABLE_EXCLUDED_KINDS),
        )
        .distinct()
    )
    open_countable = (
        select(Item.paper_id)
        .where(
            Item.is_hidden_test.is_(False),
            Item.retired_at.is_(None),
            Item.confirmed_at.is_(None),
            Item.kind.not_in(PAPER_COUNTABLE_EXCLUDED_KINDS),
        )
        .distinct()
    )
    query = (
        select(Paper)
        .where(
            Paper.public.is_(True),
            Paper.source != "calibration",
            Paper.confirmed_at.is_(None),
            Paper.id.in_(confirmed_countable),
            Paper.id.not_in(open_countable),
        )
        .order_by(Paper.id)
    )
    if after_id:
        query = query.where(Paper.id > after_id)
    if limit is not None:
        query = query.limit(max(0, int(limit)))
    return list(session.scalars(query))


def confirm_papers_without_live_items(
    session: Session,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    after_id: str | None = None,
    limit: int | None = None,
    deadline: float | None = None,
    progress: dict | None = None,
) -> dict:
    """Confirm papers that have no countable live items left.

    ``dry_run`` reports the paper ids and writes nothing. A second apply
    run confirms nothing new.
    """
    now = now or utcnow()
    papers = papers_ready_without_live_items(session, after_id=after_id, limit=limit)
    confirmed_ids: list[str] = []
    last_id = after_id or ""
    finished = True
    for paper in papers:
        if deadline is not None and time.perf_counter() >= deadline:
            finished = False
            break
        last_id = paper.id
        items = _paper_countable_items(session, paper.id)
        if not paper_ready_to_confirm(items):
            continue
        confirmed_ids.append(paper.id)
        if dry_run:
            continue
        recompute_paper(session, paper, now)
    if progress is not None:
        if not papers:
            progress["last_id"] = ""
            progress["finished"] = True
        else:
            progress["last_id"] = last_id
            progress["finished"] = bool(finished and (limit is None or len(papers) < limit))
    return {
        "dry_run": dry_run,
        "matched": len(confirmed_ids),
        "paper_ids": confirmed_ids,
    }


def recompute_item(
    session: Session,
    storage: Storage,
    item: Item,
    settings: Settings,
    now: datetime | None = None,
    *,
    queue_credits: bool = False,
) -> None:
    if item.is_hidden_test or item.kind == METADATA_CHECK_KIND:
        return
    now = now or utcnow()
    paper = session.get(Paper, item.paper_id)
    if paper is None or not paper.public:
        return
    zeroed = zeroed_contributor_ids(session, storage, paper, settings, now)
    submissions = list(session.scalars(select(Submission).where(Submission.item_id == item.id)))
    contributors = {
        row.id: row
        for row in session.scalars(
            select(Contributor).where(Contributor.id.in_({row.contributor_id for row in submissions} or {""}))
        )
    }
    from publicpapers.quality import qualities_for

    qualities = qualities_for(session, contributors)
    decision = _decision_for_submissions(
        submissions, contributors, zeroed, settings, now, item, qualities=qualities
    )
    _store_decision(item, decision, now)
    from publicpapers.ledger import credit_confirmed_item, queue_confirmed_credits

    if queue_credits:
        queue_confirmed_credits(session, [item])
    else:
        credit_confirmed_item(session, item)
    private_log(
        session,
        storage,
        kind="consensus",
        paper_id=paper.id,
        item_id=item.id,
        payload={
            "label": item.confirmed_label,
            "supporters": item.supporter_count,
            "zeroed": sorted(zeroed),
        },
    )
    recompute_paper(session, paper, now)


_DEMOTE_BATCH = 5
_DEMOTE_ITEM_LIMIT = 250
_DEMOTE_LOCK_TIMEOUT = "500ms"
_DEMOTE_STATEMENT_TIMEOUT = "10s"


def demote_confirmed_below_threshold(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    after_id: str | None = None,
    deadline: float | None = None,
    progress: dict | None = None,
    since=None,
    queue_credits: bool = False,
) -> dict[str, int]:
    """Drop confirmation that no longer meets the current weights.

    The item and its submissions stay. A paper that is no longer fully
    confirmed leaves the public pages and returns to in review. A second run
    changes nothing. Papers are recomputed in batches of 5 papers or 250
    items. Busy papers go on the retry list. The consensus job calls this.
    API startup does not.

    ``after_id`` resumes a keyset walk. ``deadline`` stops between batches
    and records the last finished paper id in ``progress``. ``since`` limits
    the walk to confirmed papers with a submission touched at or after that
    time.
    """
    from publicpapers.db import is_retryable_tx_error, set_lock_timeout, set_statement_timeout
    from publicpapers.labels import CLEAN_LABELS, FLAG_LABELS
    from publicpapers.ledger import drain_pending_credits_committed
    from publicpapers.rowlocks import item_counts_for_papers, lock_ready_papers

    clean = 0
    flag = 0
    last_id = after_id or ""
    finished = True
    retry_ids: list[str] = list((progress or {}).get("retry") or [])
    while True:
        if deadline is not None and time.perf_counter() >= deadline:
            finished = False
            break
        filters = [
            Item.confirmed_at.is_not(None),
            Item.is_hidden_test.is_(False),
            Item.paper_id > last_id,
        ]
        if since is not None:
            touched = (
                select(Item.paper_id)
                .join(Submission, Submission.item_id == Item.id)
                .where(or_(Submission.touched_at.is_(None), Submission.touched_at >= since))
            )
            filters.append(Item.paper_id.in_(touched))
        window = list(
            session.scalars(
                select(Item.paper_id)
                .where(*filters)
                .distinct()
                .order_by(Item.paper_id)
                .limit(max(_DEMOTE_BATCH * 4, _DEMOTE_BATCH))
            )
        )
        if not window:
            last_id = ""
            break
        counts = item_counts_for_papers(session, window)
        paper_ids: list[str] = []
        item_total = 0
        for paper_id in window:
            count = counts.get(paper_id, 0)
            if paper_ids and (len(paper_ids) >= _DEMOTE_BATCH or item_total + count > _DEMOTE_ITEM_LIMIT):
                break
            paper_ids.append(paper_id)
            item_total += count
            if count > _DEMOTE_ITEM_LIMIT:
                break
        try:
            set_lock_timeout(session, _DEMOTE_LOCK_TIMEOUT)
            set_statement_timeout(session, _DEMOTE_STATEMENT_TIMEOUT)
            ready, busy, partial = lock_ready_papers(session, paper_ids)
            if partial:
                session.rollback()
                set_lock_timeout(session, _DEMOTE_LOCK_TIMEOUT)
                set_statement_timeout(session, _DEMOTE_STATEMENT_TIMEOUT)
                ready, busy, partial = lock_ready_papers(
                    session, [paper_id for paper_id in paper_ids if paper_id not in partial]
                )
                busy = list(dict.fromkeys(busy + partial))
            retry_ids.extend(paper_id for paper_id in busy if paper_id not in retry_ids)
            if not ready:
                session.rollback()
                last_id = paper_ids[-1]
                if len(window) < max(_DEMOTE_BATCH * 4, _DEMOTE_BATCH) and paper_ids[-1] == window[-1]:
                    last_id = ""
                    break
                continue
            prior = [
                (item, item.confirmed_label)
                for item in session.scalars(
                    select(Item).where(
                        Item.paper_id.in_(ready),
                        Item.confirmed_at.is_not(None),
                        Item.is_hidden_test.is_(False),
                    )
                )
            ]
            recompute_papers(session, storage, settings, ready, utcnow(), queue_credits=queue_credits)
            session.commit()
            flush_deferred_storage(session)
            session.info["defer_storage"] = session.info.get("defer_storage") or []
            if queue_credits:
                drain_pending_credits_committed(session)
        except Exception as exc:
            if is_retryable_tx_error(exc):
                session.rollback()
                discard_deferred_storage(session)
                logger.warning("demote_confirmed_below_threshold skipped batch: lock timeout")
                finished = False
                retry_ids.extend(paper_id for paper_id in paper_ids if paper_id not in retry_ids)
                last_id = paper_ids[-1]
                continue
            raise
        last_id = paper_ids[-1]
        for item, label in prior:
            if item.confirmed_at is not None:
                continue
            if label in FLAG_LABELS:
                flag += 1
            elif label in CLEAN_LABELS:
                clean += 1
        session.expire_all()
        if paper_ids[-1] == window[-1] and len(window) < max(_DEMOTE_BATCH * 4, _DEMOTE_BATCH):
            last_id = ""
            break
    if retry_ids and (deadline is None or time.perf_counter() < deadline):
        remaining_retry: list[str] = []
        for paper_id in retry_ids:
            if deadline is not None and time.perf_counter() >= deadline:
                remaining_retry.append(paper_id)
                finished = False
                continue
            try:
                set_lock_timeout(session, _DEMOTE_LOCK_TIMEOUT)
                set_statement_timeout(session, _DEMOTE_STATEMENT_TIMEOUT)
                ready, busy, partial = lock_ready_papers(session, [paper_id])
                if partial or busy or not ready:
                    session.rollback()
                    remaining_retry.append(paper_id)
                    continue
                prior = [
                    (item, item.confirmed_label)
                    for item in session.scalars(
                        select(Item).where(
                            Item.paper_id == paper_id,
                            Item.confirmed_at.is_not(None),
                            Item.is_hidden_test.is_(False),
                        )
                    )
                ]
                recompute_papers(session, storage, settings, [paper_id], utcnow(), queue_credits=queue_credits)
                session.commit()
                flush_deferred_storage(session)
                if queue_credits:
                    drain_pending_credits_committed(session)
                for item, label in prior:
                    if item.confirmed_at is not None:
                        continue
                    if label in FLAG_LABELS:
                        flag += 1
                    elif label in CLEAN_LABELS:
                        clean += 1
            except Exception as exc:
                session.rollback()
                discard_deferred_storage(session)
                if is_retryable_tx_error(exc):
                    remaining_retry.append(paper_id)
                    continue
                raise
        retry_ids = remaining_retry
        if retry_ids:
            finished = False
    if progress is not None:
        progress["last_id"] = last_id
        progress["finished"] = finished and not last_id and not retry_ids
        progress["clean"] = clean
        progress["flag"] = flag
        progress["retry"] = retry_ids
    logger.info("demoted_below_threshold clean=%s flag=%s", clean, flag)
    return {"clean": clean, "flag": flag}


def recompute_all(session: Session, storage: Storage, settings: Settings) -> int:
    """Full recompute. Prefer the consensus job, which batches and commits."""
    now = utcnow()
    paper_ids = list(
        session.scalars(
            select(Item.paper_id)
            .join(Paper, Paper.id == Item.paper_id)
            .where(Item.is_hidden_test.is_(False), Paper.public.is_(True))
            .distinct()
        )
    )
    return recompute_papers(session, storage, settings, paper_ids, now)


def recompute_papers(
    session: Session,
    storage: Storage,
    settings: Settings,
    paper_ids: list[str],
    now: datetime,
    *,
    queue_credits: bool = False,
) -> int:
    """Recompute every public item on these papers. One query per table, not per item.

    Cluster membership is still per paper. A private log is written when a new
    cluster is recorded, not once per item. ``queue_credits`` snapshots missing
    confirmed-check credits instead of appending to the ledger.
    """
    if not paper_ids:
        return 0
    session.info["queued_credits"] = 0
    papers = {
        paper.id: paper
        for paper in session.scalars(select(Paper).where(Paper.id.in_(paper_ids)))
    }
    items = list(
        session.scalars(
            select(Item).where(
                Item.paper_id.in_(paper_ids),
                Item.is_hidden_test.is_(False),
            )
        )
    )
    item_ids = [item.id for item in items]
    submissions: list[Submission] = []
    if item_ids:
        submissions = list(session.scalars(select(Submission).where(Submission.item_id.in_(item_ids))))
    contributor_ids = list({row.contributor_id for row in submissions})
    contributors = {}
    if contributor_ids:
        contributors = {
            row.id: row
            for row in session.scalars(select(Contributor).where(Contributor.id.in_(contributor_ids)))
        }
    flags = list(session.scalars(select(ClusterFlag).where(ClusterFlag.paper_id.in_(paper_ids))))
    from publicpapers.quality import qualities_for

    qualities = qualities_for(session, contributor_ids)
    items_by_paper: dict[str, list[Item]] = {}
    for item in items:
        items_by_paper.setdefault(item.paper_id, []).append(item)
    submissions_by_item: dict[str, list[Submission]] = {}
    for submission in submissions:
        submissions_by_item.setdefault(submission.item_id, []).append(submission)
    flags_by_paper: dict[str, list[ClusterFlag]] = {}
    for flag in flags:
        flags_by_paper.setdefault(flag.paper_id, []).append(flag)
    counted = 0
    for paper_id in paper_ids:
        paper = papers.get(paper_id)
        if paper is None or not paper.public:
            continue
        paper_items = items_by_paper.get(paper_id, [])
        paper_submissions = [row for item in paper_items for row in submissions_by_item.get(item.id, [])]
        zeroed = _zeroed_for_paper(
            session,
            storage,
            settings,
            paper,
            paper_submissions,
            contributors,
            flags_by_paper.get(paper_id, []),
            now,
        )
        for item in paper_items:
            if item.kind in {"metadata_check", "question_extraction", "discovery", "reproduction"}:
                continue
            decision = _decision_for_submissions(
                submissions_by_item.get(item.id, []),
                contributors,
                zeroed,
                settings,
                now,
                item,
                qualities=qualities,
            )
            _store_decision(item, decision, now)
            counted += 1
        countable = [
            item
            for item in paper_items
            if item.kind not in PAPER_COUNTABLE_EXCLUDED_KINDS
        ]
        visible = [item for item in countable if item.retired_at is None]
        marked = visible if visible else [item for item in countable if item.confirmed_at is not None]
        marked_ids = {item.id for item in marked}
        _sync_paper_confirmation(
            paper,
            countable,
            [row for row in paper_submissions if row.item_id in marked_ids],
            now,
        )
    from publicpapers.ledger import credit_confirmed_items, queue_confirmed_credits

    if queue_credits:
        queue_confirmed_credits(session, items)
    else:
        credit_confirmed_items(session, items)
    return counted


def _decision_for_submissions(
    submissions: list[Submission],
    contributors: dict[str, Contributor],
    zeroed: set[str],
    settings: Settings,
    now: datetime,
    item: Item,
    qualities: dict | None = None,
) -> Decision | None:
    from publicpapers.quality import agreement_weight_inputs

    touches: list[Touch] = []
    quality_rows = qualities or {}
    for submission in submissions:
        if submission.voided_at is not None:
            continue
        contributor = contributors.get(submission.contributor_id)
        if contributor is None:
            continue
        if submission_skips_consensus(submission):
            continue
        weight = touch_weight(
            github_created_at=account_created_at(contributor),
            now=now,
            test_correct=contributor.test_correct,
            test_total=contributor.test_total,
            clustered=contributor.id in zeroed,
            **agreement_weight_inputs(quality_rows.get(contributor.id)),
        )
        family, _label = normalize_model_family(submission.model)
        touches.append(
            Touch(
                contributor_id=contributor.id,
                fingerprint=consensus_fingerprint(submission),
                label=consensus_label(submission, item),
                weight=weight,
                quote=submission.quote,
                evidence=sanitize_evidence(submission.server_evidence),
                created_at=as_utc(submission.created_at),
                model_family=family,
            )
        )
    people = [
        Person(
            contributor.id,
            account_created_at(contributor),
            as_utc(contributor.created_at),
        )
        for contributor in contributors.values()
    ]
    young_ids = young_account_ids(
        people,
        now=now,
        new_account_age=timedelta(days=settings.new_account_days),
    )
    touches = cap_young_account_weights(
        touches,
        young_ids,
        settings.young_account_item_weight_cap,
    )
    return decide(
        touches,
        clean_weight=settings.clean_pass_weight,
        flag_weight=settings.flag_weight,
        min_model_families=settings.min_model_families,
    )


def _store_decision(item: Item, decision: Decision | None, now: datetime) -> None:
    if decision is None:
        item.confirmed_label = None
        item.confirmed_fingerprint = None
        item.confirmed_quote = None
        item.confirmed_evidence = None
        item.confirmed_contributor_ids = None
        item.confirmed_at = None
        item.supporter_count = 0
        return
    item.confirmed_label = decision.label
    item.confirmed_fingerprint = decision.fingerprint
    item.confirmed_quote = decision.quote
    item.confirmed_evidence = decision.evidence
    item.confirmed_contributor_ids = list(decision.contributor_ids)
    item.supporter_count = decision.supporters
    if item.confirmed_at is None:
        item.confirmed_at = now


def _sync_paper_confirmation(
    paper: Paper,
    visible: list[Item],
    submissions: list[Submission],
    now: datetime,
) -> None:
    """Match recompute_paper, including papers whose countable items are all retired."""
    if paper_ready_to_confirm(visible):
        if paper.confirmed_at is None:
            paper.confirmed_at = now
    else:
        paper.confirmed_at = None
    live = [item for item in visible if item.retired_at is None]
    marked = live if live else [item for item in visible if item.confirmed_at is not None]
    confirmed = paper.confirmed_at is not None and paper_ready_to_confirm(visible)
    by_id = {item.id: item for item in marked}
    for submission in submissions:
        item = by_id.get(submission.item_id)
        if submission.voided_at is not None or item is None or not confirmed:
            if item is not None:
                submission.in_confirmed_result = False
            continue
        supporters = set(item.confirmed_contributor_ids or [])
        submission.in_confirmed_result = (
            consensus_fingerprint(submission) == item.confirmed_fingerprint
            and submission.contributor_id in supporters
        )


def _zeroed_for_paper(
    session: Session,
    storage: Storage,
    settings: Settings,
    paper: Paper,
    submissions: list[Submission],
    contributors: dict[str, Contributor],
    flags: list[ClusterFlag],
    now: datetime,
) -> set[str]:
    people_by_id: dict[str, Person] = {}
    for submission in submissions:
        contributor = contributors.get(submission.contributor_id)
        if contributor is None or contributor.id in people_by_id:
            continue
        people_by_id[contributor.id] = Person(
            contributor.id,
            account_created_at(contributor),
            as_utc(contributor.created_at),
        )
    people = list(people_by_id.values())
    fresh = new_account_cluster_ids(
        people,
        now=now,
        min_accounts=settings.cluster_min_accounts,
        new_account_age=timedelta(days=settings.new_account_days),
    )
    if fresh:
        _record_cluster(session, storage, paper.id, "new_account_cluster", fresh, now)
    for group in same_day_groups(
        people,
        window=timedelta(hours=settings.cluster_window_hours),
        min_accounts=settings.cluster_min_accounts,
    ):
        _record_cluster(session, storage, paper.id, "same_day_github", group, now)
    stored = list(flags)
    if fresh:
        stored = list(session.scalars(select(ClusterFlag).where(ClusterFlag.paper_id == paper.id)))
    return reviewed_abuse_ids(stored)


def _cluster_alert_payload(flag: ClusterFlag) -> dict:
    return {
        "id": flag.id,
        "paper_id": flag.paper_id,
        "reason": flag.reason,
        "contributor_ids": list(flag.contributor_ids or []),
        "created_at": as_utc(flag.created_at).isoformat(),
        "reviewed_abuse": bool(flag.reviewed_abuse),
        "reviewed_at": as_utc(flag.reviewed_at).isoformat() if flag.reviewed_at else None,
    }


def list_cluster_alerts(session: Session) -> list[dict]:
    """Stored cluster alert rows for admin review. Newest first."""
    flags = list(
        session.scalars(select(ClusterFlag).order_by(ClusterFlag.created_at.desc(), ClusterFlag.id.desc()))
    )
    return [_cluster_alert_payload(flag) for flag in flags]


def mark_cluster_reviewed_abuse(
    session: Session,
    storage: Storage,
    settings: Settings,
    flag_id: str,
    reviewed_abuse: bool,
    now: datetime | None = None,
) -> dict:
    """Admin marker on a young-account cluster. True zeroes that cluster's work."""
    now = now or utcnow()
    flag = session.get(ClusterFlag, flag_id)
    if flag is None:
        raise ApiError(404, "cluster_alert_not_found", "That cluster alert was not found.")
    if flag.reason != "new_account_cluster":
        raise ApiError(
            422,
            "cluster_alert_not_reviewable",
            "Only a young-account cluster can be marked as reviewed abuse.",
        )
    flag.reviewed_abuse = bool(reviewed_abuse)
    flag.reviewed_at = now if flag.reviewed_abuse else None
    session.flush()
    paper = session.get(Paper, flag.paper_id)
    if paper is not None:
        items = list(
            session.scalars(
                select(Item).where(
                    Item.paper_id == paper.id,
                    Item.is_hidden_test.is_(False),
                )
            )
        )
        for item in items:
            recompute_item(session, storage, item, settings, now)
    return _cluster_alert_payload(flag)


def _bound_omitted(value: object) -> bool:
    return value is None or value == ""


def _fill_omitted_grimmer_bounds(extraction: dict, answer_key: dict) -> dict:
    """Copy omitted GRIMMER scale bounds from the planted key.

    Bounds that the submission actually sent stay as submitted, so a wrong
    low or high still fails the fingerprint match.
    """
    try:
        submitted_kind = infer_check(extraction)
        key_kind = infer_check(answer_key)
    except ExtractionError:
        return extraction
    if submitted_kind != "grimmer" or key_kind != "grimmer":
        return extraction
    filled = dict(extraction)
    if _bound_omitted(filled.get("low")) and answer_key.get("low") is not None:
        filled["low"] = answer_key["low"]
    if _bound_omitted(filled.get("high")) and answer_key.get("high") is not None:
        filled["high"] = answer_key["high"]
    return filled


def extraction_for_hidden_compare(extraction: dict, item: Item) -> dict:
    """Hidden-test compare form. Ordinary consensus fingerprints stay unchanged."""
    key = item.answer_key if isinstance(item.answer_key, dict) else None
    if key is None or not isinstance(extraction, dict):
        return extraction
    packed = _packed_rows(extraction)
    if packed is None:
        return _fill_omitted_grimmer_bounds(extraction, key)
    key_rows = _packed_rows(key) or [key]
    filled_rows = []
    for index, row in enumerate(packed):
        key_row = key_rows[index] if index < len(key_rows) and isinstance(key_rows[index], dict) else key
        filled_rows.append(_fill_omitted_grimmer_bounds(row, key_row))
    filled = dict(extraction)
    filled["rows"] = filled_rows
    return filled


def hidden_extraction_matches(item: Item, extraction: dict) -> bool:
    """True when a hidden-test extraction matches the planted answer key."""
    if not item.answer_key:
        return False
    if not isinstance(extraction, dict):
        return False
    if item.kind == "reference":
        try:
            return canonical_reference_citation(extraction) == canonical_reference_citation(
                item.answer_key
            )
        except (ExtractionError, TypeError, ValueError):
            return False
    try:
        submitted = extraction_for_hidden_compare(extraction, item)
        return fingerprint(submitted, item.kind) == fingerprint(item.answer_key, item.kind)
    except (ExtractionError, TypeError, ValueError):
        return False


def _score_hidden(contributor: Contributor, item: Item, extraction: dict) -> bool:
    return hidden_extraction_matches(item, extraction)


def _contributor_admin_name(contributor: Contributor) -> str:
    return contributor.github_login or contributor.x_username or contributor.id


def _touch_ordinary_submissions(session: Session, contributor_id: str, now: datetime) -> int:
    """Mark this account's ordinary submissions so the hourly consensus job sees them."""
    rows = list(
        session.scalars(
            select(Submission)
            .join(Item, Item.id == Submission.item_id)
            .where(
                Submission.contributor_id == contributor_id,
                Item.is_hidden_test.is_(False),
                Submission.voided_at.is_(None),
            )
        )
    )
    for submission in rows:
        submission.touched_at = now
    return len(rows)


def rescore_hidden_tests(session: Session, *, dry_run: bool = False, now: datetime | None = None) -> list[dict]:
    """Recompute test_correct/test_total from stored hidden-test submissions.

    Uses the current hidden-test grader. A second run writes nothing. Confirmed
    labels are left alone; ordinary submissions of a changed account are
    touched so the consensus job recomputes those items.
    """
    now = now or utcnow()
    summaries: list[dict] = []
    contributors = list(
        session.scalars(
            select(Contributor)
            .where(Contributor.merged_into_id.is_(None))
            .order_by(Contributor.id)
        )
    )
    for contributor in contributors:
        pairs = list(
            session.execute(
                select(Submission, Item)
                .join(Item, Item.id == Submission.item_id)
                .where(
                    Submission.contributor_id == contributor.id,
                    Item.is_hidden_test.is_(True),
                )
                .order_by(Submission.created_at, Submission.id)
            )
        )
        scored_pairs = [
            (submission, item)
            for submission, item in pairs
            if not submission_skips_consensus(submission)
        ]
        before_correct = int(contributor.test_correct or 0)
        before_total = int(contributor.test_total or 0)
        if not scored_pairs and before_correct == 0 and before_total == 0:
            continue
        correct = 0
        for submission, item in scored_pairs:
            extraction = submission.extraction if isinstance(submission.extraction, dict) else {}
            if hidden_extraction_matches(item, extraction):
                correct += 1
        total = len(scored_pairs)
        changed = (before_correct, before_total) != (correct, total)
        queued = 0
        if changed and not dry_run:
            contributor.test_correct = correct
            contributor.test_total = total
            queued = _touch_ordinary_submissions(session, contributor.id, now)
        summaries.append(
            {
                "id": contributor.id,
                "login": _contributor_admin_name(contributor),
                "before_correct": before_correct,
                "before_total": before_total,
                "after_correct": correct,
                "after_total": total,
                "changed": changed,
                "queued": queued,
            }
        )
    if not dry_run:
        session.flush()
    return summaries


def _bundle_label(labels: list[str]) -> str:
    """One submission label from every row. A flagged row is not hidden by a clean one."""
    flags = [label for label in labels if label in FLAG_LABELS]
    if flags:
        unique = list(dict.fromkeys(flags))
        return unique[0] if len(unique) == 1 else INCONSISTENT
    cleans = [label for label in labels if label in CLEAN_LABELS]
    if cleans:
        return CONSISTENT if CONSISTENT in cleans else cleans[0]
    if NOT_APPLICABLE in labels:
        return NOT_APPLICABLE
    return labels[0]


def submission_skips_consensus(submission: Submission) -> bool:
    """True when a stored result must not vote consistent, inconsistent, or not_applicable."""
    if submission.server_label != NOT_APPLICABLE:
        return False
    evidence = submission.server_evidence if isinstance(submission.server_evidence, dict) else None
    return grimmer_inconclusive_note(evidence)


def _pack_rows(evaluated: list[dict]) -> tuple[str, dict, str, dict]:
    """Return label, evidence, fingerprint, and the extraction to store."""
    if len(evaluated) == 1:
        row = evaluated[0]
        return row["label"], row["evidence"], row["fingerprint"], row["normalized"]
    label = _bundle_label([row["label"] for row in evaluated])
    evidence = {
        "check": evaluated[0]["check"],
        "rows": [
            {"outcome": row["label"], "fingerprint": row["fingerprint"], **row["evidence"]}
            for row in evaluated
        ],
        "summary": "Recomputed each row in the submission.",
    }
    # A GRIMMER row that did not finish cannot confirm consistency. A flag
    # on another row still stands.
    if any(grimmer_inconclusive_note(row.get("evidence")) for row in evaluated):
        if label not in FLAG_LABELS:
            label = NOT_APPLICABLE
        evidence["note"] = GRIMMER_INCONCLUSIVE
        if label == NOT_APPLICABLE:
            evidence["reason"] = GRIMMER_INCONCLUSIVE
    digest = hashlib.sha256(
        json.dumps(sorted(row["fingerprint"] for row in evaluated), separators=(",", ":")).encode()
    ).hexdigest()
    stored = {"check": evaluated[0]["check"], "rows": [row["normalized"] for row in evaluated]}
    return label, evidence, digest, stored


def _evaluate_rows(
    session: Session,
    resolver: WorkResolver,
    item: Item,
    quote: str,
    payloads: list[dict],
) -> list[dict]:
    if len(payloads) > 40:
        raise ApiError(422, "bad_extraction", "Send at most 40 rows for one item.")
    # One check type per submission. Reject a mix before any row is resolved
    # and before the lease is marked submitted, so the caller can send one check.
    declared: list[str] = []
    for payload in payloads:
        if not isinstance(payload, dict):
            raise ApiError(422, "bad_extraction", "Each row must be a JSON object. See join.txt.")
        try:
            declared.append(infer_check(payload, item.kind))
        except ExtractionError as exc:
            raise ApiError(422, exc.code, exc.message) from exc
    if len(set(declared)) != 1:
        raise ApiError(
            422,
            "mixed_checks",
            "Every row in one submission must use the same check. "
            "The lease is still open; submit again with one check.",
        )
    evaluated = []
    for payload in payloads:
        if not isinstance(payload, dict):
            raise ApiError(422, "bad_extraction", "Each row must be a JSON object. See join.txt.")
        normalized = normalize_extraction(payload, item.kind)
        assert_grounded(normalized, _displayed_item_text(item), quote, item.kind)
        check_name = str(normalized.get("check") or "")
        needs_record = (
            item.kind == "reference"
            or check_name == "reference"
            or bool(normalized.get("title"))
            or bool(normalized.get("doi"))
        )
        if item.kind != "reference" and check_name in {
            "grim",
            "grimmer",
            "pvalue",
            "rng_match",
            "pct_count",
            "flow_count",
            "regression_row",
            "ratio_ci",
            "sig_stars",
            "effect_ci",
            "arm_sum",
            "pooled_effect",
            "diagnostic",
            "f1",
            "segmentation",
            "trial_registry",
            "editorial_notice",
            "sheet_pattern",
        }:
            needs_record = False
        paper = session.get(Paper, item.paper_id) if check_name == "editorial_notice" else None
        paper_doi = paper.doi if paper is not None else None
        # End the read transaction before Crossref, the public file fetch, or
        # any other network call. Row locks are not held yet; this also keeps
        # the connection from sitting idle-in-transaction during that I/O.
        session.commit()
        work = None
        if needs_record and not item.is_hidden_test:
            work = resolver.resolve(normalized, citation=item.text)
        label, evidence = run_check(
            normalized,
            item_kind=item.kind,
            work=work,
            quote=quote,
            item_text=item.text,
            client=getattr(resolver, "client", None),
            paper_doi=paper_doi,
        )
        evaluated.append(
            {
                "check": check_name,
                "label": label,
                "evidence": evidence,
                "fingerprint": fingerprint(normalized, item.kind),
                "normalized": normalized,
            }
        )
    return evaluated


def _require_submission_lease(
    session: Session,
    contributor: Contributor,
    lease_id: str,
    now: datetime,
    *,
    for_update: bool,
) -> tuple[Lease, Item]:
    """The caller's lease and item, checked again after evaluation when locking."""
    if for_update:
        lease = session.scalar(select(Lease).where(Lease.id == lease_id).with_for_update())
    else:
        lease = session.get(Lease, lease_id)
    if lease is None or lease.contributor_id != contributor.id:
        raise ApiError(404, "lease_not_found", "That lease is not open for this account.")
    if lease.submitted_at is not None:
        raise ApiError(409, "lease_already_submitted", "This lease was already submitted.")
    if lease.released_at is not None:
        raise ApiError(
            409,
            "lease_already_released",
            "This lease was already released. Ask for a new assignment.",
        )
    if as_utc(lease.expires_at) <= now:
        raise ApiError(409, "lease_expired", "This lease has expired.")
    item = session.get(Item, lease.item_id)
    if item is None:
        raise ApiError(404, "lease_not_found", "That lease is not open for this account.")
    live = session.scalar(
        select(Submission.id).where(
            Submission.contributor_id == contributor.id,
            Submission.item_id == item.id,
            Submission.voided_at.is_(None),
        )
    )
    if live is not None:
        raise ApiError(
            409,
            "already_submitted",
            "This account already submitted a check for this item.",
        )
    if item.retired_at is not None:
        raise ApiError(409, "item_retired", "This item is retired and does not accept a submission.")
    if item.kind == METADATA_CHECK_KIND:
        raise ApiError(
            422,
            "not_a_metadata_check",
            "This lease is a metadata check. Vote with POST /api/metadata-votes. It is not a submission.",
        )
    return lease, item


def _store_evaluated_notices(session: Session, item: Item, evaluated: list[dict]) -> None:
    """Write publisher notices after the contributor and lease rows are locked."""
    paper = None
    for row in evaluated:
        evidence = row.get("evidence") or {}
        if evidence.get("lookup") != "ok" or "notices" not in evidence:
            continue
        if paper is None:
            paper = session.get(Paper, item.paper_id)
        if paper is None:
            return
        from publicpapers.notices import replace_paper_notices

        replace_paper_notices(session, paper, list(evidence.get("notices") or []))


def accept_submission(
    session: Session,
    storage: Storage,
    settings: Settings,
    contributor: Contributor,
    resolver: WorkResolver,
    *,
    lease_id: str,
    model: str,
    quote: str,
    extraction: dict | None = None,
    extractions: list | None = None,
    bot_label: str,
    benign_explanations_checked: list | None = None,
    disproval_note: str | None = None,
) -> Submission:
    if not isinstance(model, str) or not model.strip() or len(model) > 200:
        raise ApiError(422, "bad_model", "model must be a non-empty string of at most 200 characters.")
    from publicpapers.benign import parse_benign_submission

    checked, note = parse_benign_submission(benign_explanations_checked, disproval_note)
    payloads = list(extractions) if extractions else ([extraction] if isinstance(extraction, dict) else [])
    if not payloads:
        raise ApiError(
            422,
            "bad_extraction",
            "Send extraction, or extractions as a list of rows for the same check.",
        )
    if len(json.dumps(payloads)) > 20_000:
        raise ApiError(422, "bad_extraction", "extraction must be a JSON object.")
    now = utcnow()
    lease, item = _require_submission_lease(session, contributor, lease_id, now, for_update=False)
    from publicpapers.discovery import DISCOVERY_KINDS, reproduction_blocked

    if item.kind == "reproduction":
        blocked = reproduction_blocked(session, item, contributor)
        if blocked:
            raise ApiError(
                422,
                "not_a_reproducer",
                "This account cannot reproduce this lead.",
            )
    allowed = labels_for_kind(item.kind)
    if bot_label not in allowed:
        names = ", ".join(label_list_for_kind(item.kind))
        raise ApiError(422, "bad_label", f"label must be one of: {names}.")
    session.commit()
    try:
        evaluated = _evaluate_rows(session, resolver, item, quote, payloads)
        label, evidence, digest, extraction = _pack_rows(evaluated)
        require_question_label(item, extraction, bot_label)
        require_verdict_label(item, extraction, bot_label)
    except ExtractionError as exc:
        raise ApiError(422, exc.code, exc.message) from exc
    except (TypeError, ValueError) as exc:
        raise ApiError(
            422,
            "bad_extraction",
            "The extraction could not be checked. year, n, low, high, and tails "
            "must be integers or digit strings. doi, when sent, must be a string. "
            "A reference may omit doi and is then matched on title, authors, and year.",
        ) from exc
    except UpstreamError as exc:
        raise ApiError(
            503,
            "upstream_unavailable",
            "Crossref or OpenAlex did not answer. The lease is still open; try again.",
        ) from exc
    session.commit()
    from publicpapers.db import WEB_IDLE_IN_TRANSACTION, apply_request_timeouts

    apply_request_timeouts(session, idle=WEB_IDLE_IN_TRANSACTION)
    now = utcnow()
    _lock_contributor(session, contributor)
    lease, item = _require_submission_lease(session, contributor, lease_id, now, for_update=True)
    if item.kind == "reproduction":
        blocked = reproduction_blocked(session, item, contributor)
        if blocked:
            raise ApiError(
                422,
                "not_a_reproducer",
                "This account cannot reproduce this lead.",
            )
    _store_evaluated_notices(session, item, evaluated)
    submission = Submission(
        id=new_id(),
        contributor_id=contributor.id,
        item_id=item.id,
        lease_id=lease.id,
        model=model.strip(),
        quote=quote,
        extraction=extraction,
        bot_label=bot_label,
        server_label=label,
        server_evidence=evidence,
        fingerprint=digest,
        in_confirmed_result=False,
        created_at=now,
        touched_at=now,
        benign_explanations_checked=checked,
        disproval_note=note,
    )
    session.add(submission)
    lease.submitted_at = now
    try:
        session.flush()
    except IntegrityError as exc:
        raise ApiError(
            409,
            "already_submitted",
            "This account already submitted a check for this item.",
        ) from exc
    private_log(
        session,
        storage,
        kind="submission",
        paper_id=item.paper_id,
        item_id=item.id,
        contributor_id=contributor.id,
        payload={
            "model": submission.model,
            "bot_label": bot_label,
            "server_label": label,
            "fingerprint": digest,
            "hidden_test": item.is_hidden_test,
        },
    )
    if item.kind in DISCOVERY_KINDS:
        from publicpapers.discovery import apply_discovery_submission

        apply_discovery_submission(session, item, contributor, extraction)
        invalidate_public_stats()
        return submission
    hidden = item.is_hidden_test
    if hidden:
        skip_score = label == NOT_APPLICABLE and grimmer_inconclusive_note(evidence)
        if skip_score:
            private_log(
                session,
                storage,
                kind="test_score",
                item_id=item.id,
                contributor_id=contributor.id,
                payload={"matched": None, "skipped": GRIMMER_INCONCLUSIVE, "test_total": contributor.test_total},
            )
        else:
            matched = _score_hidden(contributor, item, extraction)
            contributor.test_total = int(contributor.test_total or 0) + 1
            if matched:
                contributor.test_correct = int(contributor.test_correct or 0) + 1
            session.flush()
            private_log(
                session,
                storage,
                kind="test_score",
                item_id=item.id,
                contributor_id=contributor.id,
                payload={"matched": matched, "test_total": contributor.test_total},
            )
    # Persist the submission and drop the account lock before consensus.
    # Recompute can touch many rows; it must not stall this account's next
    # assignment or submission on the contributor lock.
    submission_id = submission.id
    item_id = item.id
    contributor_id = contributor.id
    session.commit()
    from publicpapers.db import WEB_IDLE_IN_TRANSACTION, apply_request_timeouts

    apply_request_timeouts(session, idle=WEB_IDLE_IN_TRANSACTION)
    session.info["ledger_lock"] = "none"
    stored = session.get(Submission, submission_id)
    if stored is None:
        raise ApiError(500, "submission_missing", "The submission was recorded and could not be reloaded.")
    from publicpapers.db import is_lock_timeout, is_retryable_tx_error
    from publicpapers.ledger import drain_pending_credits_committed
    from publicpapers.rowlocks import lock_paper_then_items

    credited_item_ids: list[str] = []
    try:
        if hidden:
            touched = list(
                session.scalars(
                    select(Item)
                    .join(Submission, Submission.item_id == Item.id)
                    .where(
                        Submission.contributor_id == contributor_id,
                        Item.is_hidden_test.is_(False),
                    )
                    .order_by(Item.paper_id, Item.id)
                )
            )
            by_paper: dict[str, list[str]] = {}
            seen: set[str] = set()
            for other in touched:
                if other.id in seen:
                    continue
                seen.add(other.id)
                by_paper.setdefault(other.paper_id, []).append(other.id)
            for paper_id in sorted(by_paper):
                apply_request_timeouts(session, idle=WEB_IDLE_IN_TRANSACTION)
                item_ids = sorted(by_paper[paper_id])
                if not lock_paper_then_items(session, paper_id, item_ids):
                    session.rollback()
                    discard_deferred_storage(session)
                    apply_request_timeouts(session, idle=WEB_IDLE_IN_TRANSACTION)
                    continue
                for other_id in item_ids:
                    fresh = session.get(Item, other_id)
                    if fresh is not None:
                        recompute_item(session, storage, fresh, settings, now, queue_credits=True)
                        credited_item_ids.append(other_id)
                session.commit()
                flush_deferred_storage(session)
                session.info["defer_storage"] = []
                session.info["ledger_lock"] = "none"
                apply_request_timeouts(session, idle=WEB_IDLE_IN_TRANSACTION)
        else:
            current = session.get(Item, item_id)
            if current is not None:
                if not lock_paper_then_items(session, current.paper_id, [current.id]):
                    session.rollback()
                    discard_deferred_storage(session)
                    logger.warning("submission recompute skipped: lock timeout")
                    invalidate_public_stats()
                    return stored
                fresh_item = session.get(Item, item_id)
                if fresh_item is not None:
                    session.refresh(fresh_item)
                    recompute_item(session, storage, fresh_item, settings, now, queue_credits=True)
                    credited_item_ids.append(item_id)
            session.commit()
            flush_deferred_storage(session)
            session.info["defer_storage"] = []
            session.info["ledger_lock"] = "none"
    except Exception as exc:
        if not is_lock_timeout(exc) and not is_retryable_tx_error(exc):
            raise
        session.rollback()
        discard_deferred_storage(session)
        stored = session.get(Submission, submission_id)
        if stored is None:
            raise ApiError(500, "submission_missing", "The submission was recorded and could not be reloaded.") from exc
        logger.warning("submission recompute skipped: lock timeout")
        invalidate_public_stats()
        return stored
    if credited_item_ids:
        try:
            drain_pending_credits_committed(session, item_ids=credited_item_ids, max_batches=1)
        except Exception as exc:
            session.rollback()
            discard_deferred_storage(session)
            if not is_retryable_tx_error(exc):
                logger.warning("submission credit drain skipped: %s", type(exc).__name__)
    stored = session.get(Submission, submission_id)
    if stored is None:
        raise ApiError(500, "submission_missing", "The submission was recorded and could not be reloaded.")
    invalidate_public_stats()
    return stored


def submission_for_contributor(session: Session, contributor: Contributor, submission_id: str) -> dict:
    """The server outcome for one submission. Other accounts' rows are not included."""
    submission = session.get(Submission, submission_id)
    if submission is None or submission.contributor_id != contributor.id:
        raise ApiError(404, "submission_not_found", "That submission is not on this account.")
    return submission_outcome(session, submission)


def effective_label(submission: Submission) -> str:
    """The latest amended label, or the original when nothing was amended."""
    history = submission.label_amendments or []
    if history and isinstance(history[-1], dict) and history[-1].get("label"):
        return str(history[-1]["label"])
    return submission.bot_label


def label_amendment_body(entry: dict) -> dict:
    """One amendment. Key order is the same on POST and GET."""
    return {
        "label": entry.get("label"),
        "at": entry.get("at"),
        "source": entry.get("source"),
    }


def consensus_label(submission: Submission, item: Item) -> str:
    """Discovery work stands by the amended label. A recomputed check uses the server label."""
    from publicpapers.discovery import DISCOVERY_KINDS

    if item.kind in DISCOVERY_KINDS:
        return effective_label(submission)
    return submission.server_label


def submission_outcome(session: Session, submission: Submission) -> dict:
    evidence = sanitize_evidence(submission.server_evidence if isinstance(submission.server_evidence, dict) else None)
    check = evidence.get("check")
    if not check and isinstance(submission.extraction, dict):
        check = submission.extraction.get("check")
    # Every stored submission counts, including not_applicable and sig_stars.
    # Voided rows are omitted. Other accounts' extractions are not included.
    touches = int(
        session.scalar(
            select(func.count())
            .select_from(Submission)
            .where(Submission.item_id == submission.item_id, Submission.voided_at.is_(None))
        )
        or 0
    )
    stored_rows = evidence.get("rows") if isinstance(evidence.get("rows"), list) else None
    if stored_rows:
        rows = [
            {
                "outcome": row.get("outcome"),
                "computed": {key: value for key, value in row.items() if key not in {"outcome", "fingerprint"}},
            }
            for row in stored_rows
            if isinstance(row, dict)
        ]
    else:
        rows = [{"outcome": submission.server_label, "computed": evidence}]
    return {
        "submission_id": submission.id,
        "accepted": True,
        "check": check,
        "outcome": submission.server_label,
        "computed": evidence,
        "rows": rows,
        "touches": touches,
        "voided": submission.voided_at is not None,
        "void_reason": submission.void_reason,
        "submitted_label": submission.bot_label,
        "effective_label": effective_label(submission),
        "label_amendments": [label_amendment_body(entry) for entry in (submission.label_amendments or []) if isinstance(entry, dict)],
        "benign_explanations_checked": list(submission.benign_explanations_checked or []),
        "disproval_note": submission.disproval_note,
    }


def _bundle_extraction(extraction: dict) -> list[dict]:
    rows = extraction.get("rows")
    if (
        isinstance(rows, list)
        and rows
        and isinstance(rows[0], dict)
        and "check" in rows[0]
    ):
        return list(rows)
    return [extraction]


def _packed_rows(extraction: dict) -> list[dict] | None:
    payloads = _bundle_extraction(extraction)
    if len(payloads) > 1:
        return payloads
    return None


def canonical_not_applicable_fingerprint() -> str:
    return fingerprint({"check": "not_applicable"})


def canonical_reference_fingerprint() -> str:
    return fingerprint({"check": "reference"})


def _is_not_applicable_check(submission: Submission) -> bool:
    extraction = submission.extraction if isinstance(submission.extraction, dict) else None
    if extraction is None or _packed_rows(extraction) is not None:
        return False
    check = extraction.get("check")
    if check == "not_applicable":
        return True
    if check == "code_consistency" and str(extraction.get("verdict") or "") == "not_applicable":
        return True
    return submission.server_label == NOT_APPLICABLE and check in {None, "", "none"}


def _is_reference_check(submission: Submission, item: Item | None = None) -> bool:
    extraction = submission.extraction if isinstance(submission.extraction, dict) else None
    if extraction is None or _packed_rows(extraction) is not None:
        return False
    if _is_not_applicable_check(submission):
        return False
    if item is not None and item.kind == "reference":
        return True
    check = extraction.get("check")
    named = check.strip().lower() if isinstance(check, str) else ""
    if named == "reference":
        return True
    if named in {"", "none"} and (extraction.get("title") or extraction.get("doi")):
        return True
    return False


def consensus_fingerprint(submission: Submission) -> str:
    """Fingerprint used for agreement. Legacy not_applicable and reference hashes collapse here."""
    if _is_not_applicable_check(submission):
        return canonical_not_applicable_fingerprint()
    if _is_reference_check(submission):
        return canonical_reference_fingerprint()
    rebuilt = _rebuilt_consensus_fingerprint(submission)
    if rebuilt is not None:
        return rebuilt
    return submission.fingerprint


def _rebuilt_consensus_fingerprint(submission: Submission) -> str | None:
    extraction = submission.extraction if isinstance(submission.extraction, dict) else None
    if extraction is None:
        return None
    packed = _packed_rows(extraction)
    if packed is not None:
        digests = []
        for payload in packed:
            digest = _row_fingerprint(payload, None)
            if digest is None:
                return None
            digests.append(digest)
        return hashlib.sha256(
            json.dumps(sorted(digests), separators=(",", ":")).encode()
        ).hexdigest()
    return _row_fingerprint(extraction, None)


def _row_fingerprint(payload: dict, item_kind: str | None) -> str | None:
    try:
        normalized = normalize_extraction(payload, item_kind)
        return fingerprint(normalized, item_kind)
    except (ExtractionError, TypeError, ValueError):
        return None


def normalized_stored_fingerprint(submission: Submission, item: Item) -> str | None:
    """Canonical fingerprint for a stored submission, or None when it cannot be rebuilt."""
    extraction = submission.extraction if isinstance(submission.extraction, dict) else None
    if extraction is None:
        return None
    packed = _packed_rows(extraction)
    if packed is not None:
        digests = []
        for payload in packed:
            digest = _row_fingerprint(payload, item.kind)
            if digest is None:
                return None
            digests.append(digest)
        return hashlib.sha256(
            json.dumps(sorted(digests), separators=(",", ":")).encode()
        ).hexdigest()
    if _is_not_applicable_check(submission):
        return canonical_not_applicable_fingerprint()
    if _is_reference_check(submission, item):
        return canonical_reference_fingerprint()
    return _row_fingerprint(extraction, item.kind)


_FINGERPRINT_BACKFILL_BATCH = 400
_MIXED_LABEL_SCAN_BATCH = 400
_COUNTED_SKIP_KINDS = (
    "metadata_check",
    "question_extraction",
    "discovery",
    "reproduction",
)


def _fingerprint_backfill_candidate(extraction: object, server_label: str | None) -> bool:
    """True when a stored row can still need fingerprint rewriting."""
    if not isinstance(extraction, dict):
        return False
    if _packed_rows(extraction) is not None:
        return True
    check = extraction.get("check")
    if check == "not_applicable":
        return True
    if check == "code_consistency":
        return True
    if check == "pvalue":
        return True
    if check == "regression_row":
        return True
    if check == "ratio_ci":
        return True
    if check == "reference":
        return True
    named = check.strip().lower() if isinstance(check, str) else ""
    if named in {"", "none"} and (extraction.get("title") or extraction.get("doi")):
        return True
    return server_label == NOT_APPLICABLE and check in {None, "", "none"}


def backfill_normalized_fingerprints(
    session: Session,
    *,
    batch_size: int = _FINGERPRINT_BACKFILL_BATCH,
    commit_batches: bool = False,
    max_batches: int | None = None,
    deadline: float | None = None,
    since=None,
    after_id: str = "",
    progress: dict | None = None,
) -> set[str]:
    """Rewrite legacy not_applicable, reference, and multi-row fingerprints. Safe to repeat.

    Submissions are read in keyset batches ordered by id. Only extraction,
    label, and fingerprint columns are loaded, and each batch is expired
    afterwards so a full table of JSON rows never sits in memory. Rows whose
    stored fingerprint already matches the canonical digest are left alone.
    ``since`` limits the scan to rows touched at or after that time.
    ``after_id`` resumes a previous walk. Returns the item ids whose stored
    submission fingerprints changed.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    changed_items: set[str] = set()
    last_id = after_id or ""
    batches = 0
    rewritten = 0
    finished = True
    while True:
        if max_batches is not None and batches >= max_batches:
            finished = False
            break
        if deadline is not None and time.perf_counter() >= deadline:
            logger.info(
                "normalized_fingerprints paused batches=%s rewritten=%s items=%s",
                batches,
                rewritten,
                len(changed_items),
            )
            finished = False
            break
        filters = [Submission.voided_at.is_(None), Submission.id > last_id]
        if since is not None:
            filters.append(or_(Submission.touched_at.is_(None), Submission.touched_at >= since))
        rows = list(
            session.scalars(
                select(Submission)
                .options(
                    load_only(
                        Submission.id,
                        Submission.item_id,
                        Submission.fingerprint,
                        Submission.extraction,
                        Submission.server_label,
                        Submission.touched_at,
                        Submission.voided_at,
                    )
                )
                .where(*filters)
                .order_by(Submission.id)
                .limit(batch_size)
            )
        )
        if not rows:
            last_id = ""
            break
        last_id = rows[-1].id
        batches += 1
        candidates = [
            submission
            for submission in rows
            if _fingerprint_backfill_candidate(submission.extraction, submission.server_label)
        ]
        item_ids = {submission.item_id for submission in candidates}
        items = {}
        if item_ids:
            items = {
                item.id: item
                for item in session.scalars(
                    select(Item)
                    .options(load_only(Item.id, Item.kind))
                    .where(Item.id.in_(item_ids))
                )
            }
        batch_changed: set[str] = set()
        now = utcnow()
        for submission in candidates:
            item = items.get(submission.item_id)
            if item is None:
                continue
            digest = normalized_stored_fingerprint(submission, item)
            if digest is None or digest == submission.fingerprint:
                continue
            submission.fingerprint = digest
            submission.touched_at = now
            batch_changed.add(item.id)
            rewritten += 1
        if batch_changed:
            session.flush()
            changed_items.update(batch_changed)
        if commit_batches:
            session.commit()
        session.expire_all()
        if len(rows) < batch_size:
            last_id = ""
            break
    if progress is not None:
        progress["last_id"] = last_id
        progress["finished"] = finished and not last_id
        progress["batches"] = batches
        progress["rewritten"] = rewritten
    logger.info(
        "normalized_fingerprints items=%s rewritten=%s batches=%s",
        len(changed_items),
        rewritten,
        batches,
    )
    return changed_items


def paper_ids_for_item_ids(session: Session, item_ids: set[str] | list[str]) -> list[str]:
    """Distinct paper ids for these items, in a stable order."""
    ids = [item_id for item_id in item_ids if item_id]
    if not ids:
        return []
    return list(
        session.scalars(select(Item.paper_id).where(Item.id.in_(ids)).distinct().order_by(Item.paper_id))
    )


def mixed_label_unconfirmed_paper_ids(
    session: Session,
    *,
    batch_size: int = _MIXED_LABEL_SCAN_BATCH,
    since=None,
    after_id: str = "",
    deadline: float | None = None,
    progress: dict | None = None,
) -> list[str]:
    """Public papers with an unconfirmed item whose latest labels disagree on one extraction.

    Each account still contributes only its latest non-voided submission. The
    scan loads a bounded slice of unconfirmed items at a time. ``since``
    limits the scan to items with a submission touched at or after that time.
    ``after_id`` resumes a previous walk.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    paper_ids: set[str] = set()
    last_id = after_id or ""
    finished = True
    while True:
        if deadline is not None and time.perf_counter() >= deadline:
            finished = False
            break
        filters = [
            Item.confirmed_at.is_(None),
            Item.is_hidden_test.is_(False),
            Item.retired_at.is_(None),
            Item.kind.not_in(_COUNTED_SKIP_KINDS),
            Paper.public.is_(True),
            Item.id > last_id,
        ]
        if since is not None:
            touched_items = select(Submission.item_id).where(
                or_(Submission.touched_at.is_(None), Submission.touched_at >= since)
            )
            filters.append(Item.id.in_(touched_items))
        items = list(
            session.execute(
                select(Item.id, Item.paper_id, Item.kind)
                .join(Paper, Paper.id == Item.paper_id)
                .where(*filters)
                .order_by(Item.id)
                .limit(batch_size)
            )
        )
        if not items:
            last_id = ""
            break
        last_id = items[-1].id
        item_ids = [row.id for row in items]
        kind_by_item = {row.id: row.kind for row in items}
        paper_by_item = {row.id: row.paper_id for row in items}
        submissions = list(
            session.scalars(
                select(Submission)
                .options(
                    load_only(
                        Submission.id,
                        Submission.item_id,
                        Submission.contributor_id,
                        Submission.fingerprint,
                        Submission.server_label,
                        Submission.extraction,
                        Submission.created_at,
                        Submission.voided_at,
                        Submission.bot_label,
                        Submission.label_amendments,
                    )
                )
                .where(
                    Submission.item_id.in_(item_ids),
                    Submission.voided_at.is_(None),
                )
            )
        )
        by_item: dict[str, list[Submission]] = {}
        for submission in submissions:
            by_item.setdefault(submission.item_id, []).append(submission)
        for item_id, rows in by_item.items():
            latest: dict[str, Submission] = {}
            for submission in rows:
                previous = latest.get(submission.contributor_id)
                created = as_utc(submission.created_at)
                if previous is None or created >= as_utc(previous.created_at):
                    latest[submission.contributor_id] = submission
            labels_by_fingerprint: dict[str, set[str]] = {}
            item_view = SimpleNamespace(kind=kind_by_item[item_id])
            for submission in latest.values():
                fingerprint_value = consensus_fingerprint(submission)
                label = consensus_label(submission, item_view)
                labels_by_fingerprint.setdefault(fingerprint_value, set()).add(label)
            if any(len(labels) > 1 for labels in labels_by_fingerprint.values()):
                paper_ids.add(paper_by_item[item_id])
        session.expire_all()
        if len(items) < batch_size:
            last_id = ""
            break
    if progress is not None:
        progress["last_id"] = last_id
        progress["finished"] = finished and not last_id
    return sorted(paper_ids)


def reevaluate_submissions(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    check: str = "all",
) -> int:
    """Recompute stored outcomes with the current check code, then consensus.

    ``check`` is ``all`` or one check name. Rows that no longer parse are left
    as stored. A second call changes nothing when the code is unchanged.
    """
    name = (check or "all").strip()
    changed = 0
    item_ids: set[str] = set()
    # Admin voids stay put. Every other row is recomputed, including ones
    # startup voided before the quote was compared in repaired form.
    submissions = list(session.scalars(select(Submission)))
    for submission in submissions:
        if _void_is_sticky(submission.void_reason):
            continue
        if not isinstance(submission.extraction, dict):
            continue
        payloads = _bundle_extraction(submission.extraction)
        current = str(payloads[0].get("check") or "") if payloads else ""
        if name != "all" and current != name:
            continue
        item = session.get(Item, submission.item_id)
        if item is None:
            continue
        try:
            evaluated = []
            for payload in payloads:
                normalized = normalize_extraction(payload, item.kind)
                label, evidence = run_check(
                    normalized,
                    item_kind=item.kind,
                    quote=submission.quote,
                    item_text=item.text,
                )
                evaluated.append(
                    {
                        "check": str(normalized.get("check") or ""),
                        "label": label,
                        "evidence": evidence,
                        "fingerprint": fingerprint(normalized, item.kind),
                        "normalized": normalized,
                    }
                )
            new_label, new_evidence, new_digest, _stored = _pack_rows(evaluated)
        except (ExtractionError, ApiError):
            continue
        previous = json.dumps(submission.server_evidence, sort_keys=True, default=str)
        nxt = json.dumps(new_evidence, sort_keys=True, default=str)
        was_void = submission.voided_at is not None
        if was_void and _submission_still_valid(submission, item) is not None:
            continue
        fingerprint_changed = new_digest != submission.fingerprint
        if (
            new_label == submission.server_label
            and previous == nxt
            and not fingerprint_changed
            and not was_void
        ):
            continue
        submission.server_label = new_label
        submission.server_evidence = new_evidence
        submission.fingerprint = new_digest
        if was_void:
            submission.voided_at = None
            submission.void_reason = None
        submission.touched_at = utcnow()
        changed += 1
        if not item.is_hidden_test:
            item_ids.add(item.id)
    now = utcnow()
    for item_id in item_ids:
        item = session.get(Item, item_id)
        if item is not None:
            recompute_item(session, storage, item, settings, now)
    logger.info("reevaluated_submissions changed=%s check=%s", changed, name)
    return changed


def _void_is_sticky(reason: str | None) -> bool:
    text = reason or ""
    return (
        text.startswith("admin:")
        or text.startswith(WITHDRAW_VOID_PREFIX)
        or text in {REOPEN_VOID_REASON, RELEASED_LEASE_VOID_REASON}
    )


def resolve_by_prefix(session: Session, model, ident: str, label: str):
    """One row by full id or by a prefix that matches one row.

    A short prefix used to miss, because lookup required the whole id.
    """
    token = ident.strip().lower()
    if not token or _ID_TOKEN.match(token) is None:
        raise ApiError(404, "not_found", f"No {label} {ident}.")
    if len(token) == 36:
        row = session.get(model, token)
        if row is None:
            raise ApiError(404, "not_found", f"No {label} {ident}.")
        return row
    rows = list(session.scalars(select(model).where(model.id.startswith(token)).limit(2)))
    if not rows:
        raise ApiError(404, "not_found", f"No {label} {ident}.")
    if len(rows) > 1:
        raise ApiError(409, "ambiguous_id", f"Prefix {ident} matches more than one {label}.")
    return rows[0]


EMPTY_QUESTIONS_LABEL = "An empty questions list must use label not_applicable."


def require_question_label(item: Item, extraction: dict | None, label: str) -> None:
    """An empty question list is not_applicable. Submit and amend use this check."""
    if item.kind != "question_extraction":
        return
    questions = extraction.get("questions") if isinstance(extraction, dict) else None
    if not questions and label != "not_applicable":
        raise ApiError(422, "bad_label", EMPTY_QUESTIONS_LABEL)


# Kinds whose verdict is the label. A mismatched label is not a second opinion.
VERDICT_LABEL_KINDS = frozenset({"code_consistency", "discovery", "reproduction"})


def require_verdict_label(item: Item, extraction: dict | None, label: str) -> None:
    """The submitted label has to be the verdict when the verdict is the label."""
    if item.kind not in VERDICT_LABEL_KINDS or not isinstance(extraction, dict):
        return
    verdict = str(extraction.get("verdict") or "").strip().casefold()
    if verdict and label != verdict:
        raise ApiError(
            422,
            "bad_label",
            f"The label must match the verdict. This verdict is {verdict}.",
        )


def amend_own_submission_label(
    session: Session,
    storage: Storage,
    contributor: Contributor,
    submission_id: str,
    label: str,
) -> dict:
    submission = session.get(Submission, submission_id)
    if submission is None or submission.contributor_id != contributor.id:
        raise ApiError(404, "submission_not_found", "That submission is not on this account.")
    return amend_submission_label(session, storage, submission, label, source="contributor")


def amend_submission_label(
    session: Session,
    storage: Storage,
    submission: Submission,
    label: str,
    *,
    source: str,
) -> dict:
    """Append a label correction. The original label and the server outcome stay.

    ``source`` is ``contributor`` or ``admin``. A second identical label is refused.
    """
    item = session.get(Item, submission.item_id)
    if item is None:
        raise ApiError(404, "submission_not_found", "That submission is not on this account.")
    allowed = labels_for_kind(item.kind)
    if label not in allowed:
        names = ", ".join(label_list_for_kind(item.kind))
        raise ApiError(422, "bad_label", f"label must be one of: {names}.")
    stored = submission.extraction if isinstance(submission.extraction, dict) else None
    require_question_label(item, stored, label)
    require_verdict_label(item, stored, label)
    history = list(submission.label_amendments or [])
    current = history[-1]["label"] if history else submission.bot_label
    if label == current:
        raise ApiError(409, "label_unchanged", "That label is already the latest one on this submission.")
    entry = label_amendment_body({"label": label, "at": utcnow().isoformat(), "source": source})
    history.append(entry)
    submission.label_amendments = history
    submission.touched_at = utcnow()
    private_log(
        session,
        storage,
        kind="label_amendment",
        paper_id=item.paper_id,
        item_id=item.id,
        contributor_id=submission.contributor_id,
        payload={
            "submission_id": submission.id,
            "original_label": submission.bot_label,
            "label": label,
            "source": source,
            "server_label": submission.server_label,
        },
    )
    logger.warning(
        "label_amended id=%s original=%s label=%s source=%s server=%s",
        submission.id,
        submission.bot_label,
        label,
        source,
        submission.server_label,
    )
    from publicpapers.discovery import DISCOVERY_KINDS, reapply_amended_discovery

    if item.kind in DISCOVERY_KINDS:
        reapply_amended_discovery(session, submission, item)
    return submission_outcome(session, submission)


def void_submission(session: Session, storage: Storage, settings: Settings, submission_id: str, reason: str) -> str:
    """Operator void. The reason is kept, and a later restore does not clear it.

    ``submission_id`` may be the full id or a prefix that matches one row.
    Returns the full id.
    """
    try:
        submission = resolve_by_prefix(session, Submission, submission_id, "submission")
    except ApiError as exc:
        if exc.status == 404:
            raise ApiError(404, "submission_not_found", f"No submission {submission_id}.") from exc
        raise
    text_reason = reason.strip()
    if not text_reason:
        raise ApiError(422, "bad_reason", "A void reason is required.")
    _mark_void(submission, utcnow(), f"admin: {text_reason}")
    item = session.get(Item, submission.item_id)
    if item is not None and item.kind == "reproduction":
        from publicpapers.discovery import sync_reproduction_state

        session.flush()
        sync_reproduction_state(session, item)
    elif item is not None and not item.is_hidden_test:
        recompute_item(session, storage, item, settings)
    logger.warning("admin_void id=%s reason=%s", submission.id, text_reason)
    return submission.id


def withdraw_own_submission(
    session: Session,
    storage: Storage,
    settings: Settings,
    contributor: Contributor,
    submission_id: str,
    reason: str,
) -> dict:
    """Withdraw the caller's own recent submission. The row stays for audit.

    The flag PUBLICPAPERS_SELF_WITHDRAW must be on. Hidden-test rows, rows
    outside the window, and rows already voided share one error so a hidden
    test is not revealed. Recompute runs in a later short transaction and
    queues credits instead of writing the ledger on the decision lock.
    """
    if not settings.self_withdraw:
        raise ApiError(404, "not_found", "Not Found")
    submission = session.get(Submission, submission_id)
    if submission is None or submission.contributor_id != contributor.id:
        raise ApiError(404, "submission_not_found", "That submission is not on this account.")
    text_reason = " ".join((reason or "").split())
    if len(text_reason) < WITHDRAW_REASON_MIN:
        raise ApiError(
            422,
            "bad_reason",
            f"A withdraw reason needs at least {WITHDRAW_REASON_MIN} characters.",
        )
    if len(text_reason) > WITHDRAW_REASON_MAX:
        raise ApiError(
            422,
            "bad_reason",
            f"A withdraw reason is at most {WITHDRAW_REASON_MAX} characters.",
        )
    item = session.get(Item, submission.item_id)
    now = utcnow()
    window = timedelta(hours=max(0, int(settings.self_withdraw_hours)))
    ineligible = (
        item is None
        or item.is_hidden_test
        or submission.voided_at is not None
        or as_utc(submission.created_at) < now - window
    )
    if ineligible:
        raise ApiError(409, "cannot_withdraw", CANNOT_WITHDRAW_MESSAGE)
    limit = max(0, int(settings.self_withdraw_limit))
    if limit > 0:
        recent = int(
            session.scalar(
                select(func.count())
                .select_from(Submission)
                .where(
                    Submission.contributor_id == contributor.id,
                    Submission.voided_at.is_not(None),
                    Submission.voided_at >= now - timedelta(hours=24),
                    Submission.void_reason.startswith(WITHDRAW_VOID_PREFIX),
                )
            )
            or 0
        )
        if recent >= limit:
            raise ApiError(
                429,
                "withdraw_limit",
                "This account has reached the withdrawal limit for the last 24 hours.",
            )
    stored_reason = f"{WITHDRAW_VOID_PREFIX} {text_reason}"
    _mark_void(submission, now, stored_reason)
    private_log(
        session,
        storage,
        kind="submission_withdraw",
        paper_id=item.paper_id,
        item_id=item.id,
        contributor_id=contributor.id,
        payload={
            "submission_id": submission.id,
            "reason": text_reason,
            "withdrawn_at": now.isoformat(),
        },
    )
    logger.warning("self_withdraw id=%s reason=%s", submission.id, text_reason)
    withdrawn_id = submission.id
    item_id = item.id
    paper_id = item.paper_id
    item_kind = item.kind
    hidden = item.is_hidden_test
    session.commit()
    from publicpapers.db import WEB_IDLE_IN_TRANSACTION, apply_request_timeouts
    from publicpapers.db import is_lock_timeout, is_retryable_tx_error
    from publicpapers.discovery import DISCOVERY_KINDS, reapply_amended_discovery
    from publicpapers.ledger import drain_pending_credits_committed
    from publicpapers.rowlocks import lock_paper_then_items

    apply_request_timeouts(session, idle=WEB_IDLE_IN_TRANSACTION)
    session.info["ledger_lock"] = "none"
    credited_item_ids: list[str] = []
    try:
        if not hidden:
            if not lock_paper_then_items(session, paper_id, [item_id]):
                session.rollback()
                discard_deferred_storage(session)
                logger.warning("withdraw recompute skipped: lock timeout")
            else:
                fresh_item = session.get(Item, item_id)
                fresh_submission = session.get(Submission, withdrawn_id)
                if fresh_item is not None and fresh_submission is not None:
                    session.refresh(fresh_item)
                    if item_kind in DISCOVERY_KINDS:
                        reapply_amended_discovery(session, fresh_submission, fresh_item)
                    elif item_kind != METADATA_CHECK_KIND:
                        recompute_item(
                            session,
                            storage,
                            fresh_item,
                            settings,
                            now,
                            queue_credits=True,
                        )
                        credited_item_ids.append(item_id)
                session.commit()
                flush_deferred_storage(session)
                session.info["defer_storage"] = []
                session.info["ledger_lock"] = "none"
    except Exception as exc:
        if not is_lock_timeout(exc) and not is_retryable_tx_error(exc):
            raise
        session.rollback()
        discard_deferred_storage(session)
        logger.warning("withdraw recompute skipped: lock timeout")
    if credited_item_ids:
        try:
            drain_pending_credits_committed(session, item_ids=credited_item_ids, max_batches=1)
        except Exception as exc:
            session.rollback()
            discard_deferred_storage(session)
            if not is_retryable_tx_error(exc):
                logger.warning("withdraw credit drain skipped: %s", type(exc).__name__)
    stored = session.get(Submission, withdrawn_id)
    if stored is None:
        raise ApiError(500, "submission_missing", "The withdrawal was recorded and could not be reloaded.")
    invalidate_public_stats()
    body = submission_outcome(session, stored)
    body["withdrawn"] = True
    body["withdraw_reason"] = text_reason
    return body


def _reopen_matches(session: Session, ident: str) -> list:
    """The one submission, lease, or item named by a full id or a unique prefix."""
    found = []
    for model, label in ((Submission, "submission"), (Lease, "lease"), (Item, "item")):
        try:
            found.append(resolve_by_prefix(session, model, ident, label))
        except ApiError as exc:
            if exc.code == "ambiguous_id":
                raise
            continue
    if len(found) > 1:
        raise ApiError(409, "ambiguous_id", f"Prefix {ident} matches more than one row.")
    return found


def reopen_for_resubmission(
    session: Session,
    storage: Storage,
    settings: Settings,
    ident: str,
    *,
    for_original: bool = False,
) -> dict:
    """Void one submission so that item can be assigned and submitted again.

    The old row stays, with void_reason 'item reopened for full resubmission'.
    ``ident`` is a submission id, a lease id, or an item id, full or a unique
    prefix. ``for_original`` opens a lease that the original account's next
    assignment returns. Other accounts still draw at random.
    """
    found = _reopen_matches(session, ident)
    submission = next((row for row in found if isinstance(row, Submission)), None)
    lease = next((row for row in found if isinstance(row, Lease)), None)
    item = next((row for row in found if isinstance(row, Item)), None)
    if lease is None and submission is not None:
        lease = session.get(Lease, submission.lease_id)
    if submission is None and lease is not None:
        submission = session.scalar(select(Submission).where(Submission.lease_id == lease.id))
    if item is None and submission is not None:
        item = session.get(Item, submission.item_id)
    if item is None and lease is not None:
        item = session.get(Item, lease.item_id)
    if item is None:
        raise ApiError(404, "not_found", f"No submission, lease, or item {ident}.")
    if submission is None:
        live = list(
            session.scalars(
                select(Submission).where(
                    Submission.item_id == item.id,
                    Submission.voided_at.is_(None),
                )
            )
        )
        if len(live) > 1:
            raise ApiError(
                409,
                "ambiguous_id",
                "That item has more than one submission. Pass the submission id.",
            )
        if len(live) == 1:
            submission = live[0]
            if lease is None:
                lease = session.get(Lease, submission.lease_id)
    now = utcnow()
    if submission is not None:
        _mark_void(submission, now, REOPEN_VOID_REASON)
        session.flush()
    if lease is not None:
        lease.submitted_at = None
        lease.released_at = now
        lease.release_reason = "reopened"
        lease.purpose = None
    if item.retired_at is not None:
        item.retired_at = None
    if not item.is_hidden_test:
        recompute_item(session, storage, item, settings, now)
    held: Lease | None = None
    if for_original:
        contributor_id = _original_contributor_id(session, item, submission, lease)
        held = _lease_for_original(session, contributor_id, item, settings, now)
    block = pool_block_reason(session, item)
    logger.warning(
        "reopened_item item=%s ident=%s in_pool=%s block=%s lease=%s",
        item.id,
        ident,
        block is None,
        block or "",
        None if held is None else held.id,
    )
    return {
        "item_id": item.id,
        "submission_id": None if submission is None else submission.id,
        "in_pool": block is None,
        "block": block,
        "lease_id": None if held is None else held.id,
    }


def _original_contributor_id(
    session: Session,
    item: Item,
    submission: Submission | None,
    lease: Lease | None,
) -> str:
    if submission is not None:
        return submission.contributor_id
    if lease is not None:
        return lease.contributor_id
    previous = session.scalar(
        select(Lease)
        .where(Lease.item_id == item.id, Lease.release_reason == "reopened")
        .order_by(Lease.created_at.desc())
    )
    if previous is None:
        previous = session.scalar(
            select(Lease).where(Lease.item_id == item.id).order_by(Lease.created_at.desc())
        )
    if previous is None:
        raise ApiError(404, "submission_not_found", "No original submission is on record for this item.")
    return previous.contributor_id


def _lease_for_original(
    session: Session,
    contributor_id: str,
    item: Item,
    settings: Settings,
    now: datetime,
) -> Lease:
    # An expired reopen lease still occupies uq_lease_open_contributor_item
    # until it is released. Close those rows before a second reopen inserts.
    expired = session.scalars(
        select(Lease).where(
            Lease.contributor_id == contributor_id,
            Lease.item_id == item.id,
            Lease.submitted_at.is_(None),
            Lease.released_at.is_(None),
            Lease.expires_at <= now,
        )
    )
    for lease in expired:
        lease.released_at = lease.expires_at
        lease.release_reason = "expired"
    session.flush()
    existing = session.scalar(
        select(Lease).where(
            Lease.contributor_id == contributor_id,
            Lease.item_id == item.id,
            Lease.submitted_at.is_(None),
            Lease.released_at.is_(None),
            Lease.expires_at > now,
            Lease.purpose == "reopen",
        )
    )
    if existing is not None:
        existing.expires_at = now + timedelta(minutes=settings.lease_minutes)
        existing.handed_at = None
        return existing
    lease = Lease(
        id=new_id(),
        contributor_id=contributor_id,
        item_id=item.id,
        created_at=now,
        expires_at=now + timedelta(minutes=settings.lease_minutes),
        purpose="reopen",
        handed_at=None,
    )
    session.add(lease)
    session.flush()
    return lease


def pool_block_reason(session: Session, item: Item) -> str | None:
    """Why a random assignment cannot draw this item. None when it is in the pool.

    Preferences and the random draw still decide who receives it.
    """
    paper = session.get(Paper, item.paper_id)
    if item.is_hidden_test:
        return "hidden"
    if paper is None or not paper.public:
        return "paper_not_public"
    if item.retired_at is not None:
        return "retired"
    if item.confirmed_at is not None:
        return "confirmed"
    if item.sample_key is None:
        return "no_sample_key"
    return None


def _substantive_finding_exists():
    """A confirmed paper with at least one consistent or flagged item."""
    substantive = aliased(Item)
    return (
        select(substantive.id)
        .where(
            substantive.paper_id == Paper.id,
            substantive.is_hidden_test.is_(False),
            substantive.confirmed_at.is_not(None),
            substantive.confirmed_label.in_(tuple(SUBSTANTIVE_LABELS)),
        )
        .correlate(Paper)
        .exists()
    )


def _public_confirmed_paper_filter():
    return (
        Paper.public.is_(True),
        Paper.source != "calibration",
        Paper.confirmed_at.is_not(None),
        Paper.doi.is_not(None),
        _substantive_finding_exists(),
    )


def list_confirmed_papers(session: Session, *, page: int, limit: int) -> dict:
    if page < 1 or limit < 1 or limit > 50:
        raise ApiError(422, "bad_page", "page starts at 1 and limit is an integer from 1 to 50.")
    paper_filter = _public_confirmed_paper_filter()
    total = int(session.scalar(select(func.count()).select_from(Paper).where(*paper_filter)) or 0)
    rows = session.scalars(
        select(Paper)
        .where(*paper_filter)
        .order_by(Paper.confirmed_at.desc(), Paper.doi)
        .offset((page - 1) * limit)
        .limit(limit)
    )
    papers = [
        {
            "doi": paper.doi,
            "title": _display_text(paper.title),
            "year": paper.year,
            "confirmed_at": as_utc(paper.confirmed_at).isoformat(),
        }
        for paper in rows
    ]
    return {"page": page, "limit": limit, "total": total, "papers": papers}


def recorded_submission_count(session: Session, contributor_id: str) -> int:
    """Recorded public submissions, using the same bar as the leaderboard.

    Hidden tests, calibration papers, non-public papers, and voided
    submissions are not counted. Unconfirmed papers still count here,
    because that total is already public on the leaderboard.
    """
    return int(
        session.scalar(
            select(func.count())
            .select_from(Submission)
            .join(Item, Item.id == Submission.item_id)
            .join(Paper, Paper.id == Item.paper_id)
            .where(
                Submission.contributor_id == contributor_id,
                Submission.voided_at.is_(None),
                Item.is_hidden_test.is_(False),
                Paper.public.is_(True),
                Paper.source != "calibration",
            )
        )
        or 0
    )


def contributor_confirmed_papers(
    session: Session,
    contributor_id: str,
    *,
    page: int = 1,
    limit: int = 20,
) -> dict:
    """Public confirmed papers this contributor recorded a check on.

    The paper bar matches ``/api/papers`` and ``/findings``: public, not
    calibration, confirmed, and with a DOI. A paper is listed only when
    this contributor has at least one recorded non-hidden-test submission
    on it. Unconfirmed papers, open items, non-public papers, and hidden
    tests are never named, counted, or returned.
    """
    if page < 1 or limit < 1 or limit > 50:
        raise ApiError(422, "bad_page", "page starts at 1 and limit is an integer from 1 to 50.")
    checked = (
        select(
            Item.paper_id.label("paper_id"),
            func.count(func.distinct(Item.id)).label("items_checked"),
        )
        .join(Submission, Submission.item_id == Item.id)
        .where(
            Submission.contributor_id == contributor_id,
            Submission.voided_at.is_(None),
            Item.is_hidden_test.is_(False),
        )
        .group_by(Item.paper_id)
        .subquery()
    )
    paper_filter = _public_confirmed_paper_filter()
    total = int(
        session.scalar(
            select(func.count())
            .select_from(Paper)
            .join(checked, checked.c.paper_id == Paper.id)
            .where(*paper_filter)
        )
        or 0
    )
    rows = session.execute(
        select(Paper, checked.c.items_checked)
        .join(checked, checked.c.paper_id == Paper.id)
        .where(*paper_filter)
        .order_by(Paper.confirmed_at.desc(), Paper.doi)
        .offset((page - 1) * limit)
        .limit(limit)
    ).all()
    papers = []
    for paper, items_checked in rows:
        confirmed = as_utc(paper.confirmed_at)
        field = paper.field or "other"
        papers.append(
            {
                "doi": paper.doi,
                "title": _display_text(paper.title) or paper.doi,
                "year": paper.year,
                "field": field,
                "field_label": FIELD_LABELS.get(field, field),
                "status": "confirmed",
                "items_checked": int(items_checked),
                "confirmed_at": confirmed.isoformat(),
                "confirmed_on": confirmed.strftime("%d %b %Y").lstrip("0"),
                "doi_url": f"https://doi.org/{paper.doi}",
                "paper_path": f"/lookup?doi={paper.doi}",
            }
        )
    return {
        "page": page,
        "limit": limit,
        "total": total,
        "recorded_submissions": recorded_submission_count(session, contributor_id),
        "papers": papers,
    }


_OWN_SUBMISSION_STATUSES = frozenset(
    {
        "pending",
        "confirmed",
        "confirmed_consistent",
        "confirmed_inconsistent",
        "confirmed_not_applicable",
    }
)
_OWN_SUBMISSION_VERDICTS = frozenset({"consistent", "inconsistent", "not_applicable"})
_OWN_CONSISTENT_LABELS = tuple(sorted(CLEAN_LABELS - {NOT_APPLICABLE}))
_OWN_FLAG_LABELS = tuple(sorted(FLAG_LABELS))
_ITEM_KIND_CHECK_LABELS = {
    "statistic": "Statistic check",
    "table": "Table check",
    "reference": "Reference check",
    "code_consistency": "Code check",
    "question_extraction": "Question check",
    "discovery": "Discovery check",
    "reproduction": "Reproduction check",
    "metadata_check": "Metadata check",
}
OWN_SUBMISSION_KINDS = tuple((kind, _ITEM_KIND_CHECK_LABELS[kind]) for kind in ITEM_KINDS)
OWN_SUBMISSION_VERDICT_OPTIONS = (
    ("consistent", "Consistent"),
    ("inconsistent", "Inconsistent"),
    ("not_applicable", "Not applicable"),
)
_SNIPPET_LIMIT = 240
_PUBLIC_SITE = "https://publicpaper.org"


def own_submission_share_text(summary_total: int, confirmed_count: int) -> str:
    """Aggregate contribution counts only. Never include paper titles, DOIs, or verdicts."""
    total = max(0, int(summary_total or 0))
    confirmed = max(0, int(confirmed_count or 0))
    items = "item" if total == 1 else "items"
    if total == 0:
        return (
            "I've checked items on scientific papers at Public Paper: "
            f"{_PUBLIC_SITE}"
        )
    if confirmed == 0:
        return (
            f"I've checked {total:,} {items} on scientific papers at Public Paper: "
            f"{_PUBLIC_SITE}"
        )
    confirmed_items = "item" if confirmed == 1 else "items"
    return (
        f"I've checked {total:,} {items} ({confirmed:,} {confirmed_items} confirmed) on scientific papers "
        f"at Public Paper: {_PUBLIC_SITE}"
    )


def _plain_snippet(text: str) -> str:
    cleaned = " ".join((text or "").split())
    if len(cleaned) <= _SNIPPET_LIMIT:
        return cleaned
    return cleaned[: _SNIPPET_LIMIT - 1].rstrip() + "…"


def _item_kind_check_label(kind: str) -> str:
    return _ITEM_KIND_CHECK_LABELS.get(kind, "Check")


def _pmc_article_url(pmcid: str | None) -> str | None:
    token = (pmcid or "").strip()
    if not token:
        return None
    if not token.upper().startswith("PMC"):
        token = f"PMC{token}"
    return f"https://www.ncbi.nlm.nih.gov/pmc/articles/{token}/"


def _own_submission_bar(contributor_id: str):
    """Public recorded work for one account. Hidden tests never enter this bar."""
    return (
        Submission.contributor_id == contributor_id,
        Submission.voided_at.is_(None),
        Item.is_hidden_test.is_(False),
        Paper.public.is_(True),
        Paper.source != "calibration",
    )


def _consensus_status(item: Item) -> tuple[str, str]:
    """Coarse status only. Vote counts and other accounts' labels stay off."""
    if item.confirmed_at is None or not item.confirmed_label:
        return "pending", "Waiting on peers — needs independent checks"
    if item.confirmed_label in FLAG_LABELS:
        return "confirmed_inconsistent", "Item confirmed — inconsistent"
    if item.confirmed_label == NOT_APPLICABLE:
        return "confirmed_not_applicable", "Item confirmed — not applicable"
    return "confirmed_consistent", "Item confirmed — consistent"


def _own_submission_status_clause(wanted: str):
    confirmed = (
        Item.confirmed_at.is_not(None),
        Item.confirmed_label.is_not(None),
        Item.confirmed_label != "",
    )
    if wanted == "pending":
        return (Item.confirmed_at.is_(None),)
    if wanted == "confirmed":
        return (Item.confirmed_at.is_not(None),)
    if wanted == "confirmed_consistent":
        return (
            *confirmed,
            Item.confirmed_label.notin_(_OWN_FLAG_LABELS),
            Item.confirmed_label != NOT_APPLICABLE,
        )
    if wanted == "confirmed_inconsistent":
        return (*confirmed, Item.confirmed_label.in_(_OWN_FLAG_LABELS))
    if wanted == "confirmed_not_applicable":
        return (*confirmed, Item.confirmed_label == NOT_APPLICABLE)
    return ()


def _own_submission_verdict_clause(wanted: str):
    if wanted == "consistent":
        return (Submission.server_label.in_(_OWN_CONSISTENT_LABELS),)
    if wanted == "inconsistent":
        return (Submission.server_label.in_(_OWN_FLAG_LABELS),)
    if wanted == "not_applicable":
        return (Submission.server_label == NOT_APPLICABLE,)
    return ()


def contributor_own_submissions(
    session: Session,
    contributor_id: str,
    *,
    page: int = 1,
    limit: int = 20,
    status: str | None = None,
    kind: str | None = None,
    verdict: str | None = None,
) -> dict:
    """This account's recorded submissions, newest first.

    The query is keyed only by ``contributor_id``. Hidden tests, calibration
    papers, non-public papers, and voided rows are omitted, and the payload
    never names those exclusions. Consensus is a coarse pending or confirmed
    label. Other accounts' verdicts, supporter counts, and weights are not
    included.
    """
    if page < 1 or limit < 1 or limit > 50:
        raise ApiError(422, "bad_page", "page starts at 1 and limit is an integer from 1 to 50.")
    wanted = (status or "").strip().lower()
    wanted_kind = (kind or "").strip().lower()
    wanted_verdict = (verdict or "").strip().lower()
    if wanted and wanted not in _OWN_SUBMISSION_STATUSES:
        names = ", ".join(sorted(_OWN_SUBMISSION_STATUSES))
        raise ApiError(422, "bad_status", f"status is {names}, or omitted.")
    if wanted_kind and wanted_kind not in ITEM_KINDS:
        names = ", ".join(ITEM_KINDS)
        raise ApiError(422, "bad_kind", f"kind is {names}, or omitted.")
    if wanted_verdict and wanted_verdict not in _OWN_SUBMISSION_VERDICTS:
        names = ", ".join(sorted(_OWN_SUBMISSION_VERDICTS))
        raise ApiError(422, "bad_verdict", f"verdict is {names}, or omitted.")
    bar = _own_submission_bar(contributor_id)
    counted = (
        select(
            func.count().label("total"),
            func.coalesce(
                func.sum(case((Item.confirmed_at.is_(None), 1), else_=0)),
                0,
            ).label("pending"),
            func.coalesce(
                func.sum(case((Item.confirmed_at.is_not(None), 1), else_=0)),
                0,
            ).label("confirmed"),
        )
        .select_from(Submission)
        .join(Item, Item.id == Submission.item_id)
        .join(Paper, Paper.id == Item.paper_id)
        .where(*bar)
    )
    totals = session.execute(counted).one()
    summary_total = int(totals.total or 0)
    pending_count = int(totals.pending or 0)
    confirmed_count = int(totals.confirmed or 0)
    filters = list(bar)
    filters.extend(_own_submission_status_clause(wanted))
    if wanted_kind:
        filters.append(Item.kind == wanted_kind)
    filters.extend(_own_submission_verdict_clause(wanted_verdict))
    total = int(
        session.scalar(
            select(func.count())
            .select_from(Submission)
            .join(Item, Item.id == Submission.item_id)
            .join(Paper, Paper.id == Item.paper_id)
            .where(*filters)
        )
        or 0
    )
    rows = session.execute(
        select(Submission, Item, Paper)
        .join(Item, Item.id == Submission.item_id)
        .join(Paper, Paper.id == Item.paper_id)
        .where(*filters)
        .order_by(Submission.created_at.desc(), Submission.id.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    ).all()
    paper_ids = [paper.id for _submission, _item, paper in rows]
    journals: dict[str, str] = {}
    if paper_ids:
        for paper_id, journal in session.execute(
            select(CorpusPaper.paper_id, CorpusPaper.journal).where(
                CorpusPaper.paper_id.in_(paper_ids),
                CorpusPaper.journal.is_not(None),
            )
        ):
            if paper_id and journal and paper_id not in journals:
                journals[paper_id] = journal
    submissions = []
    for submission, item, paper in rows:
        submitted = as_utc(submission.created_at)
        consensus, consensus_label = _consensus_status(item)
        own_label = submission.server_label or ""
        snippet = _plain_snippet(submission.quote or item.text)
        paper_path = None
        if (
            item.confirmed_at is not None
            and paper.confirmed_at is not None
            and paper.doi
        ):
            paper_path = f"/lookup?doi={paper.doi}"
        submissions.append(
            {
                "submission_id": submission.id,
                "paper_title": paper.title or paper.doi or "Untitled study",
                "year": paper.year,
                "journal": journals.get(paper.id),
                "doi": paper.doi,
                "doi_url": f"https://doi.org/{paper.doi}" if paper.doi else None,
                "pmcid": paper.pmcid,
                "pmc_url": _pmc_article_url(paper.pmcid),
                "paper_path": paper_path,
                "check_kind": item.kind,
                "check_kind_label": _item_kind_check_label(item.kind),
                "snippet": snippet,
                "verdict_label": label_text(own_label) if own_label else "Recorded",
                "verdict_detail": LABEL_DETAIL.get(own_label, ""),
                "consensus_status": consensus,
                "consensus_label": consensus_label,
                "submitted_at": submitted.isoformat(),
                "submitted_on": submitted.strftime("%d %b %Y, %H:%M UTC").lstrip("0"),
            }
        )
    return {
        "page": page,
        "limit": limit,
        "status": wanted,
        "kind": wanted_kind,
        "verdict": wanted_verdict,
        "total": total,
        "summary_total": summary_total,
        "pending_count": pending_count,
        "confirmed_count": confirmed_count,
        "submissions": submissions,
    }


# After norm_doi: 10.<digits>/<suffix>. Short test DOIs such as 10.2/clean still match.
_DOI_SYNTAX = re.compile(r"^10\.\d+/\S+$")


def public_paper(session: Session, doi: str) -> dict:
    needle = norm_doi(doi)
    if not needle or not _DOI_SYNTAX.match(needle):
        raise ApiError(
            422,
            "bad_doi",
            "Pass a DOI such as 10.1000/example, or omit doi to list confirmed papers.",
        )
    paper = session.scalar(select(Paper).where(Paper.doi == needle, Paper.public.is_(True)))
    if paper is None:
        return {"doi": needle, "status": "unknown"}
    return _public_paper_payload(session, paper)


def public_paper_by_pmcid(session: Session, pmcid: str) -> dict:
    try:
        key = normalize_pmcid(pmcid)
    except ValueError as exc:
        raise ApiError(422, "bad_pmcid", "Pass a PMCID such as PMC1234567.") from exc
    paper = session.scalar(select(Paper).where(Paper.pmcid == key, Paper.public.is_(True)))
    if paper is None:
        return {"doi": None, "pmcid": key, "status": "unknown"}
    return _public_paper_payload(session, paper)


def _public_paper_payload(session: Session, paper: Paper) -> dict:
    from publicpapers.notices import stored_notices

    notices = stored_notices(session, paper.id)
    if paper.confirmed_at is None:
        return {
            "doi": paper.doi,
            "paper_id": paper.id,
            "pmcid": paper.pmcid,
            "status": "unconfirmed",
            "title": _display_text(paper.title),
            "trans_title": _display_text(paper.trans_title) if paper.trans_title else "",
            "year": paper.year,
            "content_hash": paper.content_hash,
            "notices": notices,
        }
    items = list(
        session.scalars(
            select(Item)
            .where(Item.paper_id == paper.id, Item.is_hidden_test.is_(False))
            .order_by(Item.position)
        )
    )
    from publicpapers.benign import confirmed_disprovals

    confirmed_ids = [item.id for item in items if item.confirmed_label]
    notes_for = confirmed_disprovals(session, confirmed_ids)
    findings = []
    for item in items:
        if not item.confirmed_label:
            continue
        checked, notes = notes_for.get(item.id, ([], []))
        findings.append(
            {
                "kind": item.kind,
                "label": item.confirmed_label,
                "label_text": label_text(item.confirmed_label),
                "quote": _display_text(item.confirmed_quote),
                "evidence": sanitize_evidence(item.confirmed_evidence),
                "supporters": item.supporter_count,
                "benign_explanations_checked": checked,
                "disproval_notes": notes,
            }
        )
    return {
        "doi": paper.doi,
        "paper_id": paper.id,
        "pmcid": paper.pmcid,
        "status": "confirmed",
        "title": _display_text(paper.title),
        "trans_title": _display_text(paper.trans_title) if paper.trans_title else "",
        "authors": _paper_authors(paper),
        "year": paper.year,
        "field": paper.field,
        "content_hash": paper.content_hash,
        "confirmed_at": as_utc(paper.confirmed_at).isoformat(),
        "notices": notices,
        "findings": findings,
    }


def paper_page(
    session: Session,
    storage: Storage | None,
    doi: str = "",
    *,
    pmcid: str = "",
    settings: Settings | None = None,
) -> dict:
    """Public paper JSON plus the fields the HTML paper page needs.

    Full text comes from the snapshot stored at intake. Restricted licenses
    keep only the abstract, so this never fetches a publisher or PMC URL.
    """
    if (doi or "").strip():
        result = public_paper(session, doi)
    elif (pmcid or "").strip():
        result = public_paper_by_pmcid(session, pmcid)
    else:
        raise ApiError(422, "bad_doi", "Pass a DOI such as 10.1000/example, or a PMCID such as PMC1234567.")
    if result.get("status") == "unknown":
        return result
    paper = session.scalar(select(Paper).where(Paper.id == result.get("paper_id"), Paper.public.is_(True)))
    if paper is None:
        return result
    field = paper.field or "other"
    result["authors"] = _paper_authors(paper)
    result["field"] = field
    result["field_label"] = FIELD_LABELS.get(field, field)
    result["topic_field"] = paper.topic_field
    result["topic_subfield"] = paper.topic_subfield
    result["journal"] = _paper_journal(session, paper)
    result["source_links"] = paper_source_links(paper)
    result["title"] = _display_text(result.get("title") or paper.title)
    result["trans_title"] = _display_text(paper.trans_title) if paper.trans_title else ""
    result["abstract"] = strip_leading_abstract_heading(_display_text((paper.abstract_text or "").strip()))
    from publicpapers.corpus.license import FULL_TEXT_LICENSE_NOTE, paper_may_show_full_text

    show_full_text = paper_may_show_full_text(session, paper)
    result["full_text_withheld"] = not show_full_text
    result["full_text_license_note"] = FULL_TEXT_LICENSE_NOTE if not show_full_text else ""
    if show_full_text:
        result["article"] = _stored_article(storage, paper)
        if result["article"] and result["article"].get("abstract"):
            result["article"]["abstract"] = strip_leading_abstract_heading(result["article"]["abstract"])
            result["abstract"] = result["article"]["abstract"]
    else:
        result["article"] = None
    if result.get("status") != "confirmed":
        return result
    findings = []
    for finding in result.get("findings") or []:
        evidence = finding.get("evidence") if isinstance(finding.get("evidence"), dict) else {}
        check = evidence.get("check")
        check_name = check if isinstance(check, str) else None
        row = dict(finding)
        row["quote"] = _display_text(finding.get("quote"))
        row["check"] = check_name or finding.get("kind") or ""
        row["check_label"] = check_label(check_name, finding.get("kind") or "")
        row["snippet"] = _finding_snippet(row.get("quote") or "")
        row["summary"] = (evidence.get("summary") if isinstance(evidence.get("summary"), str) else "") or LABEL_DETAIL.get(
            finding.get("label") or "", ""
        )
        row["tier"] = finding_tier(finding.get("label") or "")
        findings.append(decorate_finding_display(row))
    presented = present_findings(findings)
    flagged = [row for row in presented["findings"] if is_flag(row.get("label") or "")]
    consistent = [
        row
        for row in presented["findings"]
        if (row.get("label") or "") in SUBSTANTIVE_LABELS and not is_flag(row.get("label") or "")
    ]
    result["findings"] = presented["findings"]
    result["flagged_findings"] = flagged
    result["consistent_findings"] = consistent
    result["flagged_count"] = len(flagged)
    result["consistent_count"] = presented["consistent_count"]
    result["substantive_count"] = presented["substantive_count"]
    result["citation_note_count"] = presented["citation_note_count"]
    result["finding_summary"] = presented["summary"]
    result["check_groups"] = presented["check_groups"]
    result["item_count"] = len(presented["findings"])
    if not flagged and not consistent:
        result["status"] = "no_applicable_checks"
        result["layer2"] = None
        return result
    from publicpapers.reviews import lookup_review_state

    result["layer2"] = lookup_review_state(session, paper, settings)
    return result


def _paper_journal(session: Session, paper: Paper) -> str | None:
    clauses = [CorpusPaper.paper_id == paper.id]
    if paper.doi:
        clauses.append(CorpusPaper.doi == paper.doi)
    if paper.pmcid:
        clauses.append(CorpusPaper.pmcid == paper.pmcid)
    journal = session.scalar(select(CorpusPaper.journal).where(or_(*clauses)).limit(1))
    cleaned = (journal or "").strip()
    return cleaned or None


def _stored_article(storage: Storage | None, paper: Paper) -> dict | None:
    from publicpapers.article import readable_article
    from publicpapers.context import snapshot_bytes

    raw = snapshot_bytes(storage, paper)
    if not raw:
        return None
    return readable_article(raw)


def _finding_snippet(text: str, limit: int = 140) -> str:
    return quote_snippet(text, limit)


def _public_paper_filter():
    return (Paper.public.is_(True), Paper.source != "calibration")


def retire_uncheckable_references(session: Session) -> int:
    """Mark title-less references inactive when nobody has submitted them.

    Uses the same predicate as intake. A second run retires nothing new.
    Items that already have a submission are left as they are.
    """
    touched = set(session.scalars(select(Submission.item_id).distinct()))
    reopened = set(
        session.scalars(select(Lease.item_id).where(Lease.release_reason == "reopened"))
    )
    rows = session.scalars(
        select(Item).where(
            Item.kind == "reference",
            Item.is_hidden_test.is_(False),
            Item.retired_at.is_(None),
        )
    ).all()
    now = utcnow()
    retired = 0
    for item in rows:
        if item.id in touched or item.id in reopened or reference_is_assignable(item.text):
            continue
        item.retired_at = now
        open_leases = session.scalars(
            select(Lease).where(
                Lease.item_id == item.id,
                Lease.submitted_at.is_(None),
                Lease.released_at.is_(None),
            )
        )
        for lease in open_leases:
            lease.released_at = now
            lease.release_reason = lease.release_reason or "cannot_process"
        retired += 1
    logger.info("retired_uncheckable_references count=%s", retired)
    return retired


def _submission_still_valid(submission: Submission, item: Item) -> str | None:
    """None when the stored extraction still grounds and runs. Otherwise a reason.

    The quote and the item text are repaired before they are compared, so a
    quote saved before encoding repair still matches the repaired item.
    """
    from publicpapers.checks.errors import ExtractionError
    from publicpapers.checks.pvalues import pvalue_result
    from publicpapers.checks.runner import infer_check, run_check
    from publicpapers.grounding import assert_grounded

    if not isinstance(submission.extraction, dict):
        return "extraction_not_object"
    try:
        for payload in _bundle_extraction(submission.extraction):
            extraction = normalize_extraction(payload, item.kind)
            assert_grounded(
                extraction,
                _displayed_item_text(item),
                submission.quote,
                item.kind,
                check_files=False,
            )
            kind = infer_check(extraction, item.kind)
            if kind == "pvalue":
                pvalue_result(extraction)
            elif kind in {
                "pct_count",
                "flow_count",
                "regression_row",
                "ratio_ci",
                "sig_stars",
                "effect_ci",
                "arm_sum",
                "pooled_effect",
                "diagnostic",
                "f1",
                "segmentation",
            }:
                run_check(extraction, item_kind=item.kind, quote=submission.quote)
    except ExtractionError as exc:
        return exc.code
    return None


def _mark_void(submission: Submission, now: datetime, reason: str) -> None:
    submission.voided_at = now
    submission.void_reason = reason
    submission.in_confirmed_result = False
    submission.touched_at = now


def void_submissions_on_released_leases(session: Session, storage: Storage, settings: Settings) -> int:
    """Void a submission whose lease was already released when it was stored.

    A lease released by a preference change, a manual release, expiry handling,
    or reopen cannot accept a later submission. Rows are kept. A submission
    made while the lease was still open is left alone, even if the lease was
    released afterwards. A second run voids nothing new.
    """
    rows = list(session.scalars(select(Submission).where(Submission.voided_at.is_(None))))
    now = utcnow()
    voided_ids: list[str] = []
    touched: set[str] = set()
    for submission in rows:
        lease = session.get(Lease, submission.lease_id)
        if lease is None or lease.released_at is None:
            continue
        if as_utc(lease.released_at) > as_utc(submission.created_at):
            continue
        _mark_void(submission, now, RELEASED_LEASE_VOID_REASON)
        voided_ids.append(submission.id)
        touched.add(submission.item_id)
        logger.warning(
            "voided_released_lease id=%s reason=%s",
            submission.id,
            RELEASED_LEASE_VOID_REASON,
        )
    for item_id in touched:
        item = session.get(Item, item_id)
        if item is not None and not item.is_hidden_test:
            recompute_item(session, storage, item, settings, now)
    return len(voided_ids)


def void_invalid_submissions(session: Session, storage: Storage, settings: Settings) -> int:
    """Mark stored submissions void when they fail the current quote and df rules.

    Rows are kept. Consensus skips them. A second run voids nothing new.
    Each void stores a reason, and the ids are logged. Web startup does not
    call this.
    """
    rows = list(session.scalars(select(Submission).where(Submission.voided_at.is_(None))))
    now = utcnow()
    voided_ids: list[str] = []
    touched_items: set[str] = set()
    for submission in rows:
        item = session.get(Item, submission.item_id)
        if item is None:
            _mark_void(submission, now, "item_missing")
            voided_ids.append(submission.id)
            continue
        reason = _submission_still_valid(submission, item)
        if reason is None:
            continue
        _mark_void(submission, now, reason)
        voided_ids.append(submission.id)
        if not item.is_hidden_test:
            touched_items.add(item.id)
    logger.warning(
        "voided_invalid_submissions count=%s ids=%s",
        len(voided_ids),
        ",".join(voided_ids),
    )
    for item_id in touched_items:
        item = session.get(Item, item_id)
        if item is not None:
            recompute_item(session, storage, item, settings, now)
    return len(voided_ids)


def infer_legacy_void_reason(submission: Submission, item: Item | None) -> str:
    """Why a void stored no reason.

    Startup used to void on any extraction error before void_reason existed.
    Grounding ran first, so a quote that failed before both sides were repaired
    is quote_not_in_source. sig_stars that raised because the marker was not a
    legend key is bad_stars. The quote for that second case was still in the item.
    """
    if item is None:
        return "item_missing"
    if not isinstance(submission.extraction, dict):
        return "extraction_not_object"
    from publicpapers.checks.stars import _legend, _normalize_printed, _stars
    from publicpapers.grounding import _folded
    from publicpapers.textrepair import repair_text

    raw_quote = submission.quote or ""
    raw_item = item.text or ""
    quote_raw_miss = _folded(raw_quote) not in _folded(raw_item)
    quote_repaired_hit = _folded(repair_text(raw_quote)) in _folded(repair_text(raw_item))
    bad_stars = False
    for payload in _bundle_extraction(submission.extraction):
        if str(payload.get("check") or "") != "sig_stars":
            continue
        try:
            legend_value = payload.get("legend")
            if isinstance(legend_value, list):
                legend_value = {
                    row.get("marker"): row.get("alpha")
                    for row in legend_value
                    if isinstance(row, dict)
                }
            legend = _legend(legend_value)
            stars = _stars(payload.get("stars"))
        except ExtractionError:
            bad_stars = True
            break
        if legend and _normalize_printed(stars, legend) is None:
            bad_stars = True
            break
    if quote_raw_miss and quote_repaired_hit:
        return "quote_not_in_source"
    if bad_stars:
        return "bad_stars"
    current = _submission_still_valid(submission, item)
    if current:
        return current
    return "legacy_startup_void"


def backfill_void_reasons(session: Session, storage: Storage | None = None) -> list[tuple[str, str]]:
    """Fill void_reason where an earlier pass voided a row before the column existed.

    Does not restore. The restore pass runs next and clears a reason when the
    row passes current grounding, which repairs the quote and the item text.
    """
    rows = list(
        session.scalars(
            select(Submission).where(
                Submission.voided_at.is_not(None),
                Submission.void_reason.is_(None),
            )
        )
    )
    found: list[tuple[str, str]] = []
    for submission in rows:
        item = session.get(Item, submission.item_id)
        reason = infer_legacy_void_reason(submission, item)
        submission.void_reason = reason
        found.append((submission.id, reason))
        logger.warning("backfilled_void_reason id=%s reason=%s", submission.id, reason)
        if storage is not None:
            private_log(
                session,
                storage,
                kind="void_reason_backfill",
                item_id=submission.item_id,
                contributor_id=submission.contributor_id,
                payload={"submission_id": submission.id, "void_reason": reason},
            )
    return found


def repair_author_order_labels(session: Session) -> int:
    """Refresh reference author comparisons that an older check got wrong.

    List order, accented surnames, and an abbreviated author list no longer
    fail when every printed author is on the record. The stored similarity
    counts those printed authors. A second call changes nothing. Returns how
    many rows were written.
    """
    from publicpapers.checks.references import authors_match
    from publicpapers.labels import CONSISTENT, REFERENCE_METADATA_MISMATCH
    from publicpapers.models import Item

    rows = session.scalars(
        select(Submission).where(
            Submission.server_label.in_((REFERENCE_METADATA_MISMATCH, CONSISTENT)),
            Submission.voided_at.is_(None),
        )
    ).all()
    changed = 0
    now = utcnow()
    for row in rows:
        extraction = row.extraction if isinstance(row.extraction, dict) else {}
        if extraction.get("check") != "reference":
            continue
        evidence = dict(row.server_evidence or {})
        if evidence.get("title_matches") is not True:
            continue
        if evidence.get("year_matches") is False or evidence.get("doi_matches") is False:
            continue
        printed = extraction.get("authors") or []
        record = evidence.get("record_authors") or []
        if not isinstance(printed, list) or not isinstance(record, list):
            continue
        item = session.get(Item, row.item_id)
        from publicpapers.checks.references import citation_has_ellipsis, citation_has_et_al

        citation = item.text if item is not None else None
        et_al = citation_has_et_al(printed, row.quote, citation)
        ellipsis = citation_has_ellipsis(printed, row.quote, citation)
        ok, score, matched, printed_count = authors_match(
            [str(name) for name in printed],
            [str(name) for name in record],
            et_al=et_al or ellipsis,
            prefix=et_al and not ellipsis,
        )
        if not ok:
            continue
        rounded = round(score, 4)
        fraction = f"{matched}/{printed_count}"
        if (
            row.server_label == CONSISTENT
            and evidence.get("authors_match") is True
            and evidence.get("authors_jaccard") == rounded
            and evidence.get("authors_printed_matched") == fraction
        ):
            continue
        evidence["authors_match"] = True
        evidence["authors_jaccard"] = rounded
        evidence["authors_printed_matched"] = fraction
        row.server_evidence = evidence
        row.server_label = CONSISTENT
        row.touched_at = now
        changed += 1
    return changed


def repair_item_texts(session: Session) -> list[str]:
    """Rewrite stored item text when encoding repair changes it.

    A second call changes nothing. Hidden calibration items are left alone.
    """
    from publicpapers.textrepair import repaired_or_none

    changed: list[str] = []
    rows = session.scalars(select(Item).where(Item.is_hidden_test.is_(False)))
    for item in rows:
        fixed = repaired_or_none(item.text or "")
        if fixed is None:
            continue
        item.text = fixed
        changed.append(item.id)
    flagged = list(session.scalars(select(Item).where(Item.needs_text_repair.is_(True))))
    for item in flagged:
        item.needs_text_repair = False
    logger.warning(
        "repaired_item_text count=%s ids=%s",
        len(changed),
        ",".join(changed),
    )
    return changed


def restore_voided_submissions(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    only_id: str | None = None,
) -> int:
    """Clear automatic voids that pass the current quote rules.

    The comparison uses the current stored item text, with the same repair
    applied to the quote. Admin voids and a reopen void stay voided. The
    submission row stays either way. A cleared void is also written to the
    private log with the reason it had. A second run restores nothing new.
    Web startup does not call this.
    """
    statement = select(Submission).where(Submission.voided_at.is_not(None))
    if only_id:
        statement = statement.where(Submission.id == only_id)
    rows = list(session.scalars(statement))
    restored: list[str] = []
    touched_items: set[str] = set()
    for submission in rows:
        previous = submission.void_reason
        if _void_is_sticky(previous):
            continue
        item = session.get(Item, submission.item_id)
        if item is None or item.is_hidden_test:
            continue
        current = _submission_still_valid(submission, item)
        if current is not None:
            logger.warning(
                "restore_left_void id=%s void_reason=%s current=%s",
                submission.id,
                previous or "",
                current,
            )
            continue
        submission.voided_at = None
        submission.void_reason = None
        submission.touched_at = utcnow()
        restored.append(submission.id)
        touched_items.add(item.id)
        logger.warning(
            "restored_voided_submission id=%s previous_reason=%s",
            submission.id,
            previous or "",
        )
        private_log(
            session,
            storage,
            kind="void_restored",
            item_id=submission.item_id,
            contributor_id=submission.contributor_id,
            payload={"submission_id": submission.id, "previous_reason": previous or ""},
        )
    logger.warning(
        "restored_voided_submissions count=%s ids=%s",
        len(restored),
        ",".join(restored),
    )
    now = utcnow()
    for item_id in touched_items:
        item = session.get(Item, item_id)
        if item is not None:
            recompute_item(session, storage, item, settings, now)
    return len(restored)


def release_reopened_items(session: Session, storage: Storage, settings: Settings) -> int:
    """Put a reopened item back in the random pool.

    Deleting the submission left some items confirmed, or the next boot retired
    a reference that no longer had a row. A reopened lease is the record.
    An item whose every submission is voided is not confirmed. A second run
    changes nothing.
    """
    reopened_ids = set(
        session.scalars(select(Lease.item_id).where(Lease.release_reason == "reopened"))
    )
    reopened_ids.update(
        session.scalars(
            select(Submission.item_id).where(Submission.void_reason == REOPEN_VOID_REASON)
        )
    )
    live = select(Submission.item_id).where(Submission.voided_at.is_(None))
    stuck = list(
        session.scalars(
            select(Item).where(
                Item.is_hidden_test.is_(False),
                Item.confirmed_at.is_not(None),
                Item.id.not_in(live),
            )
        )
    )
    item_ids = set(reopened_ids)
    item_ids.update(item.id for item in stuck)
    returned = 0
    now = utcnow()
    for item_id in item_ids:
        item = session.get(Item, item_id)
        if item is None or item.is_hidden_test:
            continue
        live_here = session.scalar(
            select(Submission.id).where(
                Submission.item_id == item.id,
                Submission.voided_at.is_(None),
            )
        )
        changed = False
        if item.id in reopened_ids and item.retired_at is not None:
            item.retired_at = None
            changed = True
        if item.confirmed_at is not None and live_here is None:
            changed = True
        if not changed:
            continue
        recompute_item(session, storage, item, settings, now)
        block = pool_block_reason(session, item)
        logger.warning(
            "reopened_pool id=%s in_pool=%s block=%s",
            item.id,
            block is None,
            block or "",
        )
        if block is None:
            returned += 1
    return returned


def recheck_stored_submissions(session: Session, storage: Storage, settings: Settings) -> dict[str, int]:
    """Re-ground stored submissions and run the related maintenance scans.

    Item text is repaired before quotes are compared. Automatic voids that
    now ground are restored, then rows that fail the current quote and df
    rules are voided. A second run changes nothing when the stored rows
    already match those rules. Web startup does not call this.
    """
    retired = retire_uncheckable_references(session)
    repaired_items = repair_item_texts(session)
    repaired_authors = repair_author_order_labels(session)
    if repaired_authors:
        logger.info("repaired_author_order count=%s", repaired_authors)
    backfilled = backfill_void_reasons(session, storage)
    restored = restore_voided_submissions(session, storage, settings)
    voided = void_invalid_submissions(session, storage, settings)
    released_leases = void_submissions_on_released_leases(session, storage, settings)
    reopened = release_reopened_items(session, storage, settings)
    return {
        "retired_references": retired,
        "repaired_items": len(repaired_items),
        "repaired_authors": repaired_authors,
        "backfilled_void_reasons": len(backfilled),
        "restored": restored,
        "voided": voided,
        "voided_released_leases": released_leases,
        "reopened": reopened,
    }


def invalidate_public_stats() -> None:
    """Drop the cached counts so the next read includes a submission just stored."""
    global _stats_cached_at, _stats_cached, _stats_refreshing, _field_cached_at, _field_cached
    with _stats_cv:
        _stats_cached = None
        _stats_cached_at = None
        _stats_refreshing = False
        _field_cached = None
        _field_cached_at = None
        _stats_cv.notify_all()


def public_stats(session: Session, *, now: datetime | None = None, cache_seconds: int = 0) -> dict:
    """Public counts. One refresh runs at a time.

    A request that arrives while a refresh is in flight waits briefly and
    then uses the cached payload. It does not start a second query.
    """
    global _stats_cached_at, _stats_cached, _stats_refreshing
    if cache_seconds <= 0:
        return _public_stats(session, now=now, cache_seconds=0)
    with _stats_cv:
        fresh = _cached_stats(cache_seconds)
        if fresh is not None:
            return fresh
        if _stats_refreshing:
            _stats_cv.wait(timeout=5)
            cached = _cached_stats(cache_seconds) or _stale_stats()
            if cached is not None:
                return cached
            return _blank_stats()
        _stats_refreshing = True
    try:
        payload = _public_stats(session, now=now, cache_seconds=cache_seconds)
    except Exception:
        with _stats_cv:
            _stats_refreshing = False
            _stats_cv.notify_all()
        raise
    with _stats_cv:
        _stats_cached = dict(payload)
        _stats_cached_at = utcnow()
        _stats_refreshing = False
        _stats_cv.notify_all()
    return payload


def _cached_stats(cache_seconds: int) -> dict | None:
    if _stats_cached is None or _stats_cached_at is None:
        return None
    age = (utcnow() - _stats_cached_at).total_seconds()
    if age < cache_seconds:
        return dict(_stats_cached)
    return None


def _stale_stats() -> dict | None:
    if _stats_cached is None:
        return None
    return dict(_stats_cached)


# Homepage and /api/stats snapshots must carry these keys. An older stored
# payload missing any of them is rebuilt instead of served.
REQUIRED_STATS_KEYS = (
    "papers_indexed",
    "papers",
    "papers_queued",
    "papers_unchecked",
    "papers_in_progress",
    "papers_confirmed",
    "items_confirmed",
    "touches",
    "touches_24h",
    "contributors",
    "findings_consistent",
    "findings_flagged",
    "papers_initially_consistent",
    "papers_initially_flagged",
    "papers_fully_confirmed",
    "papers_fully_consistent",
    "papers_fully_flagged",
    "new_research_items",
    "new_research_confirmed",
    "fields_indexed",
    "fields_queued",
    "fields_in_progress",
    "fields_confirmed",
    "fields_opened",
    "checks_by_model",
)


def stats_are_complete(stats: dict | None) -> bool:
    """True when a stats payload has every field the current homepage needs."""
    return isinstance(stats, dict) and all(key in stats for key in REQUIRED_STATS_KEYS)


def _blank_stats() -> dict:
    return {
        "papers_indexed": 0,
        "papers": 0,
        "papers_queued": 0,
        "papers_unchecked": 0,
        "papers_in_progress": 0,
        "papers_confirmed": 0,
        "items_checked": 0,
        "items_confirmed": 0,
        "touches": 0,
        "touches_24h": 0,
        "contributors": 0,
        "findings_consistent": 0,
        "findings_flagged": 0,
        "papers_initially_consistent": 0,
        "papers_initially_flagged": 0,
        "papers_fully_confirmed": 0,
        "papers_fully_consistent": 0,
        "papers_fully_flagged": 0,
        "new_research_items": 0,
        "new_research_confirmed": 0,
        "fields_indexed": [],
        "fields_queued": [],
        "fields_in_progress": [],
        "fields_confirmed": [],
        "fields_opened": [],
        "checks_by_model": [],
        "recent_confirmed": [],
    }


def _public_stats(session: Session, *, now: datetime | None = None, cache_seconds: int = 0) -> dict:
    """Counts only. Confirmed findings are those on papers that are already public.

    An item is checked once it has any submission. The label does not matter:
    a seeded-generator no_match counts the same as a GRIM result. A paper is
    unchecked until then, in progress after a submission, and confirmed when
    every item has cleared its bar. Nothing here is a quote, an extraction, or
    a label from work that is still open.
    """
    now = now or utcnow()
    day_ago = now - timedelta(hours=24)
    touched_papers = (
        select(Item.paper_id)
        .join(Submission, Submission.item_id == Item.id)
        .where(Item.is_hidden_test.is_(False))
        .distinct()
    )
    paper_filter = _public_paper_filter()
    papers = int(
        session.scalar(select(func.count()).select_from(Paper).where(*paper_filter)) or 0
    )
    papers_finished = int(
        session.scalar(
            select(func.count()).select_from(Paper).where(*paper_filter, Paper.confirmed_at.is_not(None))
        )
        or 0
    )
    papers_confirmed = int(
        session.scalar(
            select(func.count())
            .select_from(Paper)
            .where(*paper_filter, Paper.confirmed_at.is_not(None), _substantive_finding_exists())
        )
        or 0
    )
    papers_in_progress = int(
        session.scalar(
            select(func.count())
            .select_from(Paper)
            .where(*paper_filter, Paper.confirmed_at.is_(None), Paper.id.in_(touched_papers))
        )
        or 0
    )
    papers_unchecked = papers - papers_finished - papers_in_progress
    papers_queued = papers_unchecked
    papers_indexed = _papers_indexed(session)
    (
        fields_indexed,
        fields_opened,
        fields_queued,
        fields_in_progress,
        fields_confirmed,
        checks_by_model,
    ) = _field_breakdowns(session, cache_seconds=cache_seconds)
    public_touch = (
        Item.is_hidden_test.is_(False),
        Paper.public.is_(True),
        Paper.source != "calibration",
    )
    from publicpapers.discovery import DISCOVERY_KINDS

    items_checked = int(
        session.scalar(
            select(func.count(func.distinct(Submission.item_id)))
            .select_from(Submission)
            .join(Item, Item.id == Submission.item_id)
            .join(Paper, Paper.id == Item.paper_id)
            .where(*public_touch, Item.kind.not_in(DISCOVERY_KINDS))
        )
        or 0
    )
    # Aggregate only. Confirmed-check details stay private until the whole study
    # clears the bar. confirmed_at is selective, and ix_items_confirmed_at covers it.
    items_confirmed = int(
        session.scalar(
            select(func.count())
            .select_from(Item)
            .join(Paper, Paper.id == Item.paper_id)
            .where(
                Item.confirmed_at.is_not(None),
                Item.confirmed_label.is_not(None),
                Item.confirmed_label != "",
                Item.is_hidden_test.is_(False),
                Paper.public.is_(True),
                Paper.source != "calibration",
            )
        )
        or 0
    )
    touches = int(
        session.scalar(
            select(func.count(Submission.id))
            .select_from(Submission)
            .join(Item, Item.id == Submission.item_id)
            .join(Paper, Paper.id == Item.paper_id)
            .where(*public_touch)
        )
        or 0
    )
    touches_24h = int(
        session.scalar(
            select(func.count(Submission.id))
            .select_from(Submission)
            .join(Item, Item.id == Submission.item_id)
            .join(Paper, Paper.id == Item.paper_id)
            .where(*public_touch, Submission.created_at >= day_ago)
        )
        or 0
    )
    contributors = int(
        session.scalar(
            select(func.count()).select_from(Contributor).where(Contributor.merged_into_id.is_(None))
        )
        or 0
    )
    finding_rows = session.execute(
        select(Item.confirmed_label, func.count())
        .join(Paper, Paper.id == Item.paper_id)
        .where(
            *paper_filter,
            Paper.confirmed_at.is_not(None),
            _substantive_finding_exists(),
            Item.is_hidden_test.is_(False),
            Item.confirmed_label.is_not(None),
        )
        .group_by(Item.confirmed_label)
    ).all()
    findings_consistent = 0
    findings_flagged = 0
    for label, count in finding_rows:
        if label in CLEAN_LABELS and label != NOT_APPLICABLE:
            findings_consistent += int(count)
        elif label in FLAG_LABELS:
            findings_flagged += int(count)
    confirmed_ids = list(
        session.scalars(
            select(Paper.id).where(
                *paper_filter,
                Paper.confirmed_at.is_not(None),
                _substantive_finding_exists(),
            )
        )
    )
    initially_consistent, initially_flagged = _study_outcome_splits(session, confirmed_ids)
    fully_ids = _fully_confirmed_paper_ids(session, confirmed_ids)
    fully_consistent, fully_flagged = _study_outcome_splits(session, fully_ids)
    new_research_items, new_research_confirmed = _new_research_counts(session)
    recent = []
    for paper in session.scalars(
        select(Paper)
        .where(*paper_filter, Paper.confirmed_at.is_not(None), Paper.doi.is_not(None), _substantive_finding_exists())
        .order_by(Paper.confirmed_at.desc())
        .limit(5)
    ):
        recent.append(
            {
                "doi": paper.doi,
                "title": _display_text(paper.title),
                "year": paper.year,
                "confirmed_at": as_utc(paper.confirmed_at).isoformat(),
            }
        )
    return {
        "papers_indexed": papers_indexed,
        "papers": papers,
        "papers_queued": papers_queued,
        "papers_unchecked": papers_unchecked,
        "papers_in_progress": papers_in_progress,
        "papers_confirmed": papers_confirmed,
        "items_checked": items_checked,
        "items_confirmed": items_confirmed,
        "touches": touches,
        "touches_24h": touches_24h,
        "contributors": contributors,
        "findings_consistent": findings_consistent,
        "findings_flagged": findings_flagged,
        "papers_initially_consistent": initially_consistent,
        "papers_initially_flagged": initially_flagged,
        "papers_fully_confirmed": len(fully_ids),
        "papers_fully_consistent": fully_consistent,
        "papers_fully_flagged": fully_flagged,
        "new_research_items": new_research_items,
        "new_research_confirmed": new_research_confirmed,
        "fields_indexed": fields_indexed,
        "fields_queued": fields_queued,
        "fields_in_progress": fields_in_progress,
        "fields_confirmed": fields_confirmed,
        "fields_opened": fields_opened,
        "checks_by_model": checks_by_model,
        "recent_confirmed": recent,
    }


def arrange_field_counts(pairs: list[tuple[str, int]], labels: dict[str, str] | None = None) -> list[dict]:
    """Largest fields first. Unknown values join Other, which is always last.

    At most ten slices. A longer tail is folded into Other. An empty set is
    an empty list, so a fresh database does not divide by zero.
    """
    names = labels if labels is not None else FIELD_LABELS
    known = set(names)
    buckets: dict[str, int] = {}
    for field, count in pairs:
        key = field if field in known else "other"
        if not key:
            key = "other"
        buckets[key] = buckets.get(key, 0) + int(count or 0)
    named = sorted(
        ((key, count) for key, count in buckets.items() if key != "other" and count > 0),
        key=lambda row: (-row[1], names.get(row[0], row[0])),
    )
    other = buckets.get("other", 0)
    if len(named) > 9:
        other += sum(count for _, count in named[9:])
        named = named[:9]
    ordered = list(named)
    if other > 0:
        ordered.append(("other", other))
    total = sum(count for _, count in ordered)
    if total <= 0:
        return []
    slices = []
    for key, count in ordered:
        share = count / total
        slices.append(
            {
                "field": key,
                "label": names.get(key, "Other"),
                "count": count,
                "share": round(share, 4),
                "percent": _field_percent(share),
            }
        )
    return slices


def _field_percent(share: float) -> str:
    rounded = round(share * 100, 1)
    if rounded == int(rounded):
        return f"{int(rounded)}%"
    return f"{rounded:.1f}%"


_PIE_TONES = (
    "biology",
    "medicine",
    "chemistry",
    "physics",
    "math",
    "engineering",
    "computer_science",
    "psychology",
    "social_science",
    "other",
)


def arrange_model_counts(pairs: list[tuple[str, int]]) -> list[dict]:
    """Checks by model family. Blank names are Unspecified and stay last.

    Raw strings, including agent suffixes, roll up to a high-level family.
    Unrecognized names join Other. More than ten named families fold the
    smallest into Other, which sits just before Unspecified. Other is never
    listed twice.
    """
    counts: dict[str, int] = {}
    for raw, count in pairs:
        amount = int(count or 0)
        if amount <= 0:
            continue
        key, _label = normalize_model_family(raw)
        counts[key] = counts.get(key, 0) + amount
    named = sorted(
        (
            (key, count)
            for key, count in counts.items()
            if key not in {"unspecified", "other"} and count > 0
        ),
        key=lambda row: (-row[1], MODEL_FAMILY_LABELS.get(row[0], row[0])),
    )
    other = counts.get("other", 0)
    if len(named) > 9:
        other += sum(count for _, count in named[9:])
        named = named[:9]
    ordered = [(key, count, MODEL_FAMILY_LABELS[key]) for key, count in named]
    if other > 0:
        ordered.append(("other", other, "Other"))
    unspecified = counts.get("unspecified", 0)
    if unspecified > 0:
        ordered.append(("unspecified", unspecified, "Unspecified"))
    total = sum(count for _, count, _label in ordered)
    if total <= 0:
        return []
    slices = []
    for index, (key, count, label) in enumerate(ordered):
        share = count / total
        slices.append(
            {
                "model": key,
                "label": label,
                "count": count,
                "share": round(share, 4),
                "percent": _field_percent(share),
                "tone": _PIE_TONES[index % len(_PIE_TONES)],
            }
        )
    return slices


def pie_wedges(slices: list[dict]) -> list[dict]:
    """Filled pie wedges. One slice is a disk. An empty list stays empty."""
    if not slices:
        return []
    cx, cy, radius = 100.0, 100.0, 92.0
    if len(slices) == 1:
        only = dict(slices[0])
        only["tone"] = only.get("tone") or only.get("field")
        only["path"] = (
            f"M {cx - radius:.2f} {cy:.2f} "
            f"A {radius:.2f} {radius:.2f} 0 1 1 {cx + radius:.2f} {cy:.2f} "
            f"A {radius:.2f} {radius:.2f} 0 1 1 {cx - radius:.2f} {cy:.2f} Z"
        )
        return [only]
    angle = -math.pi / 2
    total = sum(int(item["count"]) for item in slices) or 1
    wedges = []
    for item in slices:
        sweep = int(item["count"]) / total * 2 * math.pi
        start_x = cx + radius * math.cos(angle)
        start_y = cy + radius * math.sin(angle)
        angle += sweep
        end_x = cx + radius * math.cos(angle)
        end_y = cy + radius * math.sin(angle)
        large = 1 if sweep > math.pi else 0
        wedge = dict(item)
        wedge["tone"] = wedge.get("tone") or wedge.get("field")
        wedge["path"] = (
            f"M {cx:.2f} {cy:.2f} L {start_x:.2f} {start_y:.2f} "
            f"A {radius:.2f} {radius:.2f} 0 {large} 1 {end_x:.2f} {end_y:.2f} Z"
        )
        wedges.append(wedge)
    return wedges


def _touched_paper_ids():
    return (
        select(Item.paper_id)
        .join(Submission, Submission.item_id == Item.id)
        .where(Item.is_hidden_test.is_(False))
        .distinct()
    )


def _field_breakdowns(
    session: Session, *, cache_seconds: int
) -> tuple[list[dict], list[dict], list[dict], list[dict], list[dict], list[dict]]:
    """Field groups and checks by model.

    Production keeps them for ten minutes. A caller that disables the stats
    cache, including the test suite, reads the tables directly. Queued, in
    progress, and confirmed counts stay on ``papers``, not ``corpus_papers``.
    """
    global _field_cached_at, _field_cached
    if cache_seconds > 0:
        with _stats_lock:
            if _field_cached is not None and _field_cached_at is not None:
                age = (utcnow() - _field_cached_at).total_seconds()
                if age < _FIELD_CACHE_SECONDS:
                    return _field_cached
    from publicpapers.corpus.fieldcounts import indexed_field_pairs

    paper_filter = _public_paper_filter()
    touched = _touched_paper_ids()
    indexed = arrange_field_counts(indexed_field_pairs(session))
    opened = arrange_field_counts(_field_pairs(session, Paper.field, *paper_filter))
    queued = arrange_field_counts(
        _field_pairs(
            session,
            Paper.field,
            *paper_filter,
            Paper.confirmed_at.is_(None),
            Paper.id.not_in(touched),
        )
    )
    in_progress = arrange_field_counts(
        _field_pairs(
            session,
            Paper.field,
            *paper_filter,
            Paper.confirmed_at.is_(None),
            Paper.id.in_(touched),
        )
    )
    confirmed = arrange_field_counts(
        _field_pairs(
            session,
            Paper.field,
            *paper_filter,
            Paper.confirmed_at.is_not(None),
            _substantive_finding_exists(),
        )
    )
    models = arrange_model_counts(_model_pairs(session))
    payload = (indexed, opened, queued, in_progress, confirmed, models)
    if cache_seconds > 0:
        with _stats_lock:
            _field_cached = payload
            _field_cached_at = utcnow()
    return payload


def _study_outcome_splits(session: Session, paper_ids: list[str]) -> tuple[int, int]:
    """Consistent / flagged Layer 1 confirmed studies.

    A study is Flagged when any of its confirmed, non-hidden items has a
    flag label. Otherwise it is Consistent. Empty input returns zeros.
    """
    if not paper_ids:
        return 0, 0
    rows = session.execute(
        select(
            Item.paper_id,
            func.max(case((Item.confirmed_label.in_(tuple(FLAG_LABELS)), 1), else_=0)),
        )
        .where(
            Item.paper_id.in_(paper_ids),
            Item.is_hidden_test.is_(False),
            Item.confirmed_at.is_not(None),
            Item.confirmed_label.is_not(None),
        )
        .group_by(Item.paper_id)
    ).all()
    flagged = sum(1 for _paper_id, flag in rows if int(flag or 0) == 1)
    consistent = len(paper_ids) - flagged
    return consistent, flagged


def _fully_confirmed_paper_ids(session: Session, paper_ids: list[str]) -> list[str]:
    """Layer 1 confirmed studies that also reached Layer 2 review consensus."""
    if not paper_ids:
        return []
    from publicpapers.reviews import live_reviews_for_paper, review_consensus_reached

    from publicpapers.config import Settings
    from publicpapers.models import PaperReview

    settings = Settings()
    min_count = int(settings.review_min_count)
    candidates = {
        paper_id
        for paper_id, _count in session.execute(
            select(PaperReview.paper_id, func.count())
            .where(
                PaperReview.voided_at.is_(None),
                PaperReview.paper_id.in_(paper_ids),
            )
            .group_by(PaperReview.paper_id)
            .having(func.count() >= min_count)
        ).all()
    }
    reached: list[str] = []
    for paper_id in paper_ids:
        if paper_id not in candidates:
            continue
        reviews = live_reviews_for_paper(session, paper_id)
        if review_consensus_reached(reviews, settings):
            reached.append(paper_id)
    return reached


def _new_research_counts(session: Session) -> tuple[int, int]:
    """Public New Research counts. Private leads are never included.

    Items are the public entries on the New Research page: each Layer 2
    consensus open question, plus each public finding (a lead with
    ``status == "public"``). Confirmed items are those public findings,
    which appear only after independent reproduction.
    """
    from publicpapers.models import Lead
    from publicpapers.reviews import count_published_open_questions

    public_findings = int(
        session.scalar(select(func.count()).select_from(Lead).where(Lead.status == "public")) or 0
    )
    questions = count_published_open_questions(session)
    return questions + public_findings, public_findings


def _field_pairs(session: Session, column, *filters) -> list[tuple[str, int]]:
    rows = session.execute(select(column, func.count()).where(*filters).group_by(column)).all()
    return [(str(field or "other"), int(count or 0)) for field, count in rows]


def _model_pairs(session: Session) -> list[tuple[str, int]]:
    """Recorded public submissions, grouped by the stored model string.

    Matches the public touches scope: non-voided rows on public,
    non-calibration papers and non-hidden-test items. Confirmation is
    not required. Family labels are applied later, so the stored value
    stays verbatim.
    """
    rows = session.execute(
        select(Submission.model, func.count())
        .select_from(Submission)
        .join(Item, Item.id == Submission.item_id)
        .join(Paper, Paper.id == Item.paper_id)
        .where(
            Submission.voided_at.is_(None),
            Item.is_hidden_test.is_(False),
            Paper.public.is_(True),
            Paper.source != "calibration",
        )
        .group_by(Submission.model)
    ).all()
    return [(str(model or ""), int(count or 0)) for model, count in rows]


def _papers_indexed(session: Session) -> int:
    """Indexed corpus rows. Postgres uses the planner estimate when it is large.

    ``COUNT(*)`` on a few hundred thousand rows is the slow part of the
    homepage. ``pg_class.reltuples`` is enough once the table is big.
    SQLite, and a small or unanalyzed Postgres table, use an exact count.
    """
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        estimate = session.scalar(
            text(
                """
                SELECT c.reltuples
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relname = 'corpus_papers' AND n.nspname = current_schema()
                """
            )
        )
        if estimate is not None and float(estimate) > 10000:
            return int(estimate)
    return int(session.scalar(select(func.count()).select_from(CorpusPaper)) or 0)


def recent_confirmed(session: Session, limit: int = 20) -> list[dict]:
    papers = session.scalars(
        select(Paper)
        .where(
            Paper.public.is_(True),
            Paper.source != "calibration",
            Paper.confirmed_at.is_not(None),
            Paper.doi.is_not(None),
            _substantive_finding_exists(),
        )
        .order_by(Paper.confirmed_at.desc())
        .limit(limit)
    )
    return [{"doi": paper.doi, "title": _display_text(paper.title), "year": paper.year} for paper in papers]


def check_label(check: str | None, kind: str) -> str:
    raw = (check or "").strip().lower()
    if raw in _FINDING_KIND_LABELS:
        return _FINDING_KIND_LABELS[raw]
    if kind == "reference":
        return "Reference"
    if kind == "table":
        return "Table"
    if kind == "statistic":
        return "Statistic"
    return raw.replace("_", " ") or "Check"


def recomputed_text(evidence: dict | None) -> str:
    """One sentence for the values the server recomputed. No account data."""
    evidence = evidence or {}
    check = str(evidence.get("check") or "")
    if check == "grim":
        return _grim_line("GRIM", evidence)
    if check == "grimmer":
        return _grimmer_line(evidence)
    if check == "pvalue":
        return _pvalue_line(evidence)
    if check == "reference":
        return _reference_line(evidence)
    if check == "rng_match":
        summary = evidence.get("summary")
        if isinstance(summary, str) and summary.strip():
            return summary.strip()
        return "Recomputed seeded-generator match from the printed values."
    if check in {
        "pct_count",
        "flow_count",
        "regression_row",
        "ratio_ci",
        "sig_stars",
        "effect_ci",
        "arm_sum",
        "pooled_effect",
        "diagnostic",
        "f1",
        "segmentation",
        "trial_registry",
        "editorial_notice",
        "sheet_pattern",
    }:
        summary = evidence.get("summary")
        if isinstance(summary, str) and summary.strip():
            return summary.strip()
        return "Recomputed the printed figures inside their rounding ranges."
    reason = evidence.get("reason")
    if isinstance(reason, str) and reason.strip():
        return f"Recomputed: {reason.strip()}."
    return "The server recomputed this check from the printed values."


def _grim_line(name: str, evidence: dict) -> str:
    mean = evidence.get("mean")
    n = evidence.get("n")
    if mean is None or n is None:
        return _reason_line(name, evidence)
    if evidence.get("consistent") is True:
        return f"Recomputed {name}: mean {mean} with n = {n} can occur for integer data."
    if evidence.get("consistent") is False:
        return f"Recomputed {name}: mean {mean} with n = {n} cannot occur for integer data."
    return _reason_line(name, evidence)


def _grimmer_line(evidence: dict) -> str:
    mean = evidence.get("mean")
    sd = evidence.get("sd")
    n = evidence.get("n")
    if mean is None or sd is None or n is None:
        return _reason_line("GRIMMER", evidence)
    if evidence.get("consistent") is True:
        return f"Recomputed GRIMMER: mean {mean}, sd {sd}, n = {n} can occur for integer data."
    if evidence.get("consistent") is False:
        return f"Recomputed GRIMMER: mean {mean}, sd {sd}, n = {n} cannot occur for integer data."
    return _reason_line("GRIMMER", evidence)


def _format_p_for_display(value: object) -> str:
    """Scientific notation for a small p. A floor is display only."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if number == 0.0:
        return "0"
    if abs(number) < 1e-16:
        return "< 1e-16"
    if abs(number) < 1e-3:
        return f"{number:.3e}"
    return f"{number:.6g}"


def _pvalue_line(evidence: dict) -> str:
    parts: list[str] = []
    if evidence.get("p_recomputed") is not None:
        parts.append(f"p = {_format_p_for_display(evidence['p_recomputed'])}")
    if evidence.get("statistic") is not None:
        test = evidence.get("test") or "statistic"
        parts.append(f"{test} = {evidence['statistic']}")
    if evidence.get("df") is not None:
        parts.append(f"df = {evidence['df']}")
    if evidence.get("p_reported") is not None:
        parts.append(f"printed p {evidence['p_reported']}")
    if parts:
        return "Recomputed p-value: " + ", ".join(str(part) for part in parts) + "."
    return _reason_line("p-value", evidence)


def _reference_line(evidence: dict) -> str:
    title = evidence.get("record_title")
    year = evidence.get("record_year")
    if evidence.get("retracted") is True:
        shown = title or "the cited work"
        return f"Recomputed reference: {shown} is marked retracted."
    if evidence.get("resolved") is False:
        return "Recomputed reference: the cited identifier did not resolve."
    bits = [str(bit) for bit in (title, year) if bit not in (None, "")]
    if bits:
        return "Recomputed reference: " + ", ".join(bits) + "."
    return "Recomputed reference: the cited record was compared with the printed citation."


def _reason_line(name: str, evidence: dict) -> str:
    reason = evidence.get("reason")
    if isinstance(reason, str) and reason.strip():
        return f"Recomputed {name}: {reason.strip()}."
    return f"Recomputed {name} from the printed values."


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _clean_findings_text(value: str | None, limit: int) -> str | None:
    text_value = " ".join((value or "").split())
    if not text_value:
        return None
    return text_value[:limit]


def finding_author_clause(author: str | None):
    """Case-insensitive author substring. Cast keeps SQLite JSON and Postgres JSONB aligned."""
    needle = _clean_findings_text(author, _FINDINGS_AUTHOR_LIMIT)
    if needle is None:
        return None
    pattern = f"%{_like_escape(needle)}%"
    return cast(Paper.authors, String).ilike(pattern, escape="\\")


def finding_category_clauses(category: str | None) -> list:
    """Broad field, assignment sub-category, or a stored topic name."""
    raw = _clean_findings_text(category, _FINDINGS_CATEGORY_LIMIT)
    if raw is None:
        return []
    try:
        topic = resolve_topic_name(raw)
    except ValueError:
        topic = None
    if topic:
        return paper_filter_clauses(Paper, AssignmentFilter(topic=topic))
    pattern = f"%{_like_escape(raw)}%"
    return [
        or_(
            Paper.field.ilike(pattern, escape="\\"),
            Paper.topic_field.ilike(pattern, escape="\\"),
            Paper.topic_subfield.ilike(pattern, escape="\\"),
        )
    ]


def findings_category_choices() -> list[tuple[str, str]]:
    """Dropdown values for the findings category filter."""
    choices = [(field, FIELD_LABELS[field]) for field in FIELDS]
    for key, spec in SUBCATEGORIES.items():
        choices.append((key, str(spec["label"])))
    return choices


def paper_source_links(paper: Paper) -> list[dict]:
    """Direct reading and download links for the original paper."""
    links: list[dict] = []
    pmc_url = _pmc_article_url(paper.pmcid)
    if pmc_url:
        links.append({"label": "PMC article", "url": pmc_url, "kind": "pmc"})
        links.append({"label": "Download PDF", "url": pmc_url.rstrip("/") + "/pdf/", "kind": "pdf"})
    if paper.doi:
        links.append({"label": "DOI", "url": f"https://doi.org/{paper.doi}", "kind": "doi"})
    openalex = (paper.openalex_id or "").strip()
    if openalex:
        if openalex.startswith("https://"):
            href = openalex
        elif openalex.startswith("W"):
            href = f"https://openalex.org/{openalex}"
        else:
            href = ""
        if href:
            links.append({"label": "OpenAlex", "url": href, "kind": "openalex"})
    return links


def _display_text(value: str | None) -> str:
    from publicpapers.textrepair import repair_text

    return repair_text(value or "")


def _paper_authors(paper: Paper) -> list[str]:
    raw = paper.authors if isinstance(paper.authors, list) else []
    names = []
    for entry in raw:
        if isinstance(entry, str) and entry.strip():
            names.append(_display_text(entry).strip())
    return names


def _finding_clauses(
    status: str | None,
    kind: str | None,
    author: str | None = None,
    category: str | None = None,
) -> list:
    """Same bar as a paper page: the paper is public and every item cleared."""
    # One pass over substantive papers, not a correlated probe per finding.
    # A confirmed paper can still lack a substantive label when every item
    # closed as not_applicable, so the paper id set stays in the filter.
    substantive_papers = (
        select(Item.paper_id)
        .where(
            Item.is_hidden_test.is_(False),
            Item.confirmed_at.is_not(None),
            Item.confirmed_label.in_(tuple(SUBSTANTIVE_LABELS)),
        )
        .distinct()
    )
    clauses = [
        Paper.public.is_(True),
        Paper.source != "calibration",
        Paper.confirmed_at.is_not(None),
        Paper.doi.is_not(None),
        Paper.id.in_(substantive_papers),
        Item.is_hidden_test.is_(False),
        Item.confirmed_at.is_not(None),
        Item.confirmed_label.in_(tuple(CONFIRMING_LABELS)),
    ]
    if status == "consistent":
        clauses.append(Item.confirmed_label.in_(tuple(CLEAN_LABELS)))
    elif status == "flagged":
        clauses.append(Item.confirmed_label.in_(tuple(FLAG_LABELS)))
    if kind:
        clauses.append(Item.confirmed_evidence["check"].as_string() == kind)
    author_clause = finding_author_clause(author)
    if author_clause is not None:
        clauses.append(author_clause)
    clauses.extend(finding_category_clauses(category))
    return clauses


def _public_finding(item: Item, paper: Paper) -> dict:
    evidence = sanitize_evidence(item.confirmed_evidence if isinstance(item.confirmed_evidence, dict) else None)
    check = evidence.get("check")
    check_name = check if isinstance(check, str) else None
    confirmed = as_utc(item.confirmed_at)
    field = paper.field or "other"
    row = {
        "doi": paper.doi,
        "paper_id": paper.id,
        "title": _display_text(paper.title) or paper.doi,
        "journal": None,
        "year": paper.year,
        "authors": _paper_authors(paper),
        "field": field,
        "field_label": FIELD_LABELS.get(field, field),
        "topic_field": paper.topic_field,
        "topic_subfield": paper.topic_subfield,
        "pmcid": paper.pmcid,
        "source_links": paper_source_links(paper),
        "kind": item.kind,
        "check": check_name or item.kind,
        "check_label": check_label(check_name, item.kind),
        "label": item.confirmed_label,
        "label_text": label_text(item.confirmed_label or ""),
        "tier": finding_tier(item.confirmed_label or ""),
        "quote": _display_text(item.confirmed_quote),
        "evidence": evidence,
        "recomputed": recomputed_text(evidence),
        "supporters": item.supporter_count,
        "confirmed_at": confirmed.isoformat(),
        "confirmed_on": confirmed.strftime("%d %b %Y").lstrip("0"),
    }
    return decorate_finding_display(row)


def recent_findings(
    session: Session,
    *,
    limit: int = 10,
    page: int = 1,
    status: str | None = None,
    kind: str | None = None,
    author: str | None = None,
    category: str | None = None,
    cache_seconds: int = 0,
) -> dict:
    """Confirmed findings only, newest first.

    The home page and GET /api/findings/recent share a short cache of the
    unfiltered first page. Filtered pages always read the database.
    """
    global _findings_cached_at, _findings_cached
    status = status or None
    kind = kind or None
    author = _clean_findings_text(author, _FINDINGS_AUTHOR_LIMIT)
    category = _clean_findings_text(category, _FINDINGS_CATEGORY_LIMIT)
    cacheable = (
        cache_seconds > 0
        and page == 1
        and status is None
        and kind is None
        and author is None
        and category is None
        and limit == 10
    )
    if cacheable:
        with _findings_lock:
            if _findings_cached is not None and _findings_cached_at is not None:
                age = (utcnow() - _findings_cached_at).total_seconds()
                if age < cache_seconds:
                    return copy.deepcopy(_findings_cached)
    payload = _recent_findings(
        session,
        limit=limit,
        page=page,
        status=status,
        kind=kind,
        author=author,
        category=category,
        cache_seconds=cache_seconds,
    )
    if cacheable:
        with _findings_lock:
            _findings_cached = copy.deepcopy(payload)
            _findings_cached_at = utcnow()
    return payload


def _recent_findings(
    session: Session,
    *,
    limit: int,
    page: int,
    status: str | None,
    kind: str | None,
    author: str | None = None,
    category: str | None = None,
    cache_seconds: int = 0,
) -> dict:
    if page < 1 or page > _FINDINGS_PAGE_CAP or limit < 1 or limit > 50:
        raise ApiError(
            422,
            "bad_page",
            f"page starts at 1 and stops at {_FINDINGS_PAGE_CAP}, and limit is an integer from 1 to 50.",
        )
    if status is not None and status not in {"consistent", "flagged"}:
        raise ApiError(422, "bad_filter", "status is consistent or flagged.")
    if kind is not None and kind not in _FINDING_KIND_VALUES:
        names = ", ".join(name for name, _label in FINDING_KINDS)
        raise ApiError(422, "bad_filter", f"kind is {names}.")
    clauses = _finding_clauses(status, kind, author, category)
    count_key = (status or "", kind or "", author or "", category or "")
    total = None
    if cache_seconds > 0:
        with _findings_count_lock:
            cached = _findings_count_cache.get(count_key)
            if cached is not None and (utcnow() - cached[0]).total_seconds() < cache_seconds:
                total = cached[1]
    if total is None:
        total = int(
            session.scalar(
                select(func.count())
                .select_from(Item)
                .join(Paper, Paper.id == Item.paper_id)
                .where(*clauses)
            )
            or 0
        )
        if cache_seconds > 0:
            with _findings_count_lock:
                _findings_count_cache[count_key] = (utcnow(), total)
    rows = session.execute(
        select(Item, Paper)
        .join(Paper, Paper.id == Item.paper_id)
        .where(*clauses)
        .order_by(Item.confirmed_at.desc(), Item.id)
        .offset((page - 1) * limit)
        .limit(limit)
    ).all()
    return {
        "page": page,
        "limit": limit,
        "total": total,
        "status": status or "",
        "kind": kind or "",
        "author": author or "",
        "category": category or "",
        "findings": [_public_finding(item, paper) for item, paper in rows],
    }


def _group_consistent_findings(findings: list[dict]) -> list[dict]:
    groups: list[dict] = []
    index: dict[str, dict] = {}
    for finding in findings:
        key = finding.get("check_label") or finding.get("check") or "Check"
        group = index.get(key)
        if group is None:
            group = {"check_label": key, "findings": []}
            index[key] = group
            groups.append(group)
        group["findings"].append(finding)
    return groups


def _paper_finding_entry(paper: Paper, items: list[Item]) -> dict:
    findings = [_public_finding(item, paper) for item in items]
    presented = present_findings(findings)
    flagged = [row for row in presented["findings"] if is_flag(row["label"] or "")]
    consistent = presented["consistent"]
    confirmed = as_utc(paper.confirmed_at) if paper.confirmed_at is not None else None
    field = paper.field or "other"
    return {
        "doi": paper.doi,
        "paper_id": paper.id,
        "title": _display_text(paper.title) or paper.doi,
        "authors": _paper_authors(paper),
        "year": paper.year,
        "field": field,
        "field_label": FIELD_LABELS.get(field, field),
        "topic_field": paper.topic_field,
        "topic_subfield": paper.topic_subfield,
        "pmcid": paper.pmcid,
        "source_links": paper_source_links(paper),
        "confirmed_at": confirmed.isoformat() if confirmed is not None else "",
        "confirmed_on": confirmed.strftime("%d %b %Y").lstrip("0") if confirmed is not None else "",
        "item_count": len(presented["findings"]),
        "flagged_count": len(flagged),
        "consistent_count": len(consistent),
        "substantive_count": presented["substantive_count"],
        "citation_note_count": presented["citation_note_count"],
        "finding_summary": presented["summary"],
        "top_label": top_finding_label(presented),
        "lookup_href": paper_lookup_href(doi=paper.doi, pmcid=paper.pmcid),
        "flagged": flagged,
        "consistent": consistent,
        "consistent_groups": _group_consistent_findings(consistent),
        "check_groups": presented["check_groups"],
        "collapse_consistent": True,
        "collapse_citation_notes": True,
    }


def recent_finding_papers(
    session: Session,
    *,
    limit: int = FINDINGS_PAPER_PAGE_SIZE,
    page: int = 1,
    status: str | None = None,
    kind: str | None = None,
    author: str | None = None,
    category: str | None = None,
) -> dict:
    """Confirmed studies, newest paper first, with the matching items on each paper.

    Papers are paged first. Items for that page load in one query so a paper
    with hundreds of items does not become one query per row.
    """
    if page < 1 or limit < 1 or limit > 50:
        raise ApiError(422, "bad_page", "page starts at 1 and limit is an integer from 1 to 50.")
    if status is not None and status not in {"consistent", "flagged"}:
        raise ApiError(422, "bad_filter", "status is consistent or flagged.")
    if kind is not None and kind not in _FINDING_KIND_VALUES:
        names = ", ".join(name for name, _label in FINDING_KINDS)
        raise ApiError(422, "bad_filter", f"kind is {names}.")
    author = _clean_findings_text(author, _FINDINGS_AUTHOR_LIMIT)
    category = _clean_findings_text(category, _FINDINGS_CATEGORY_LIMIT)
    clauses = _finding_clauses(status, kind, author, category)
    matched = (
        select(Paper.id.label("paper_id"), Paper.confirmed_at.label("confirmed_at"))
        .join(Item, Item.paper_id == Paper.id)
        .where(*clauses)
        .distinct()
        .subquery()
    )
    total = int(session.scalar(select(func.count()).select_from(matched)) or 0)
    paper_ids = list(
        session.scalars(
            select(matched.c.paper_id)
            .order_by(matched.c.confirmed_at.desc(), matched.c.paper_id)
            .offset((page - 1) * limit)
            .limit(limit)
        ).all()
    )
    papers_by_id: dict[str, Paper] = {}
    items_by_paper: dict[str, list[Item]] = {paper_id: [] for paper_id in paper_ids}
    if paper_ids:
        for paper in session.scalars(select(Paper).where(Paper.id.in_(paper_ids))).all():
            papers_by_id[paper.id] = paper
        item_rows = session.scalars(
            select(Item)
            .join(Paper, Paper.id == Item.paper_id)
            .where(Item.paper_id.in_(paper_ids), *clauses)
            .order_by(Item.position, Item.id)
        ).all()
        for item in item_rows:
            items_by_paper.setdefault(item.paper_id, []).append(item)
    papers = []
    for paper_id in paper_ids:
        paper = papers_by_id.get(paper_id)
        if paper is None:
            continue
        papers.append(_paper_finding_entry(paper, items_by_paper.get(paper_id, [])))
    return {
        "page": page,
        "limit": limit,
        "total": total,
        "status": status or "",
        "kind": kind or "",
        "author": author or "",
        "category": category or "",
        "papers": papers,
    }


def parse_leaderboard_window(window: str, *, now: datetime | None = None) -> tuple[str, datetime | None]:
    name = (window or "all").strip().lower() or "all"
    if name == "all":
        return "all", None
    days = _LEADERBOARD_WINDOWS.get(name)
    if days is None:
        raise ApiError(422, "bad_window", "window is all, 30d, or 7d.")
    moment = now or utcnow()
    return name, moment - timedelta(days=days)


def reset_leaderboard_cache() -> None:
    """Drop cached leaderboard rows. Tests call this between cases."""
    with _leaderboard_cache_guard:
        _leaderboard_cache.clear()
        _leaderboard_fill_locks.clear()


def _leaderboard_window_key(window: str | None, since: datetime | None) -> str | None:
    """Stable cache key for a leaderboard window.

    Named windows stay constant across requests. A raw ``since`` datetime
    changes every call, so it is not used as a key. ``None`` means the
    request cannot be cached safely.
    """
    if window is not None:
        name = (window or "all").strip().lower() or "all"
        if name == "all" or name in _LEADERBOARD_WINDOWS:
            return name
        return None
    if since is None:
        return "all"
    return None


def _leaderboard_cache_key(session: Session, limit: int, window_key: str) -> tuple[int, int, str]:
    bind = session.get_bind()
    return (id(bind) if bind is not None else 0, int(limit), window_key)


def _copy_leaderboard_rows(rows: tuple[dict, ...] | list[dict]) -> list[dict]:
    return [dict(row) for row in rows]


def _cached_leaderboard_rows(key: tuple[int, int, str], now: float) -> list[dict] | None:
    cached = _leaderboard_cache.get(key)
    if cached is None or cached[0] <= now:
        return None
    return _copy_leaderboard_rows(cached[1])


def _leaderboard_settings(settings: Settings | None) -> Settings:
    if settings is not None:
        return settings
    # Read current env without filling the process-wide get_settings cache.
    return Settings()


def _leaderboard_score(
    *,
    submissions: int,
    confirmed_checks: int,
    papers_helped: int,
    layer2_reviews: int,
    layer2_consensus_reviews: int,
    raised_questions: int,
    discovery_findings: int,
    public_leads: int,
    settings: Settings,
) -> int:
    return (
        submissions * int(settings.leaderboard_submission_points)
        + confirmed_checks * int(settings.leaderboard_confirmed_check_points)
        + papers_helped * int(settings.leaderboard_paper_helped_points)
        + layer2_reviews * int(settings.leaderboard_layer2_review_points)
        + layer2_consensus_reviews * int(settings.leaderboard_layer2_consensus_points)
        + raised_questions * int(settings.leaderboard_raised_question_points)
        + discovery_findings * int(settings.leaderboard_discovery_finding_points)
        + public_leads * int(settings.leaderboard_public_lead_points)
    )


def _layer2_consensus_paper_ids(session: Session, settings: Settings) -> list[str]:
    """Paper ids whose live reviews already meet Layer 2 consensus.

    Reuses ``review_consensus_reached`` so the leaderboard bonus follows the
    same count and model-family rules as public Layer 2 pages.
    """
    from publicpapers.reviews import review_consensus_reached

    paper_ids = list(
        session.scalars(
            select(PaperReview.paper_id)
            .join(Paper, Paper.id == PaperReview.paper_id)
            .where(
                PaperReview.voided_at.is_(None),
                Paper.public.is_(True),
            )
            .group_by(PaperReview.paper_id)
            .having(func.count() >= int(settings.review_min_count))
        )
    )
    if not paper_ids:
        return []
    reviews = list(
        session.scalars(
            select(PaperReview).where(
                PaperReview.paper_id.in_(paper_ids),
                PaperReview.voided_at.is_(None),
            )
        )
    )
    by_paper: dict[str, list[PaperReview]] = {}
    for review in reviews:
        by_paper.setdefault(review.paper_id, []).append(review)
    return [
        paper_id
        for paper_id, rows in by_paper.items()
        if review_consensus_reached(rows, settings)
    ]


def _leaderboard_rows_uncached(
    session: Session,
    limit: int,
    *,
    since: datetime | None,
    settings: Settings,
    quality_view: bool,
) -> list[dict]:
    if quality_view:
        from publicpapers.quality import apply_quality_leaderboard

        base = _compute_leaderboard_rows(session, max(limit, 500), since=since, settings=settings)
        return apply_quality_leaderboard(session, base, settings)[:limit]
    return _compute_leaderboard_rows(session, limit, since=since, settings=settings)


def leaderboard_rows(
    session: Session,
    limit: int = 100,
    *,
    since: datetime | None = None,
    window: str | None = None,
    cache_seconds: int = 0,
    settings: Settings | None = None,
    view: str | None = None,
) -> list[dict]:
    """Public Layer 1, Layer 2, and Discovery work, ranked by score.

    ``since`` limits each source to a window using that source's own
    timestamp. Hidden tests, calibration papers, non-public papers, voided
    submissions, voided reviews, private leads, and failed reproductions
    are not counted. Score uses the configurable leaderboard weights.

    A value of 0 or less skips the cache. Callers receive a copy, so mutating
    the returned list or a row cannot change the stored ranking. Pass the
    window name (``all``, ``7d``, ``30d``) so a rolling ``since`` still hits.
    """
    resolved = _leaderboard_settings(settings)
    quality_view = (view or "").strip().lower() == "quality" or bool(resolved.leaderboard_quality_rank)
    if quality_view:
        from publicpapers.quality import note_quality_view_requested

        try:
            with session.begin_nested():
                note_quality_view_requested(session)
        except Exception:
            pass
    if cache_seconds <= 0:
        return _leaderboard_rows_uncached(
            session, limit, since=since, settings=resolved, quality_view=quality_view
        )
    window_key = _leaderboard_window_key(window, since)
    if window_key is None:
        return _leaderboard_rows_uncached(
            session, limit, since=since, settings=resolved, quality_view=quality_view
        )
    if quality_view:
        window_key = f"{window_key}:quality"
    key = _leaderboard_cache_key(session, limit, window_key)
    now = time.monotonic()
    with _leaderboard_cache_guard:
        hit = _cached_leaderboard_rows(key, now)
        if hit is not None:
            return hit
        fill_lock = _leaderboard_fill_locks.get(key)
        if fill_lock is None:
            fill_lock = threading.Lock()
            _leaderboard_fill_locks[key] = fill_lock
    with fill_lock:
        now = time.monotonic()
        with _leaderboard_cache_guard:
            hit = _cached_leaderboard_rows(key, now)
            if hit is not None:
                return hit
        computed = _leaderboard_rows_uncached(
            session, limit, since=since, settings=resolved, quality_view=quality_view
        )
        stored = tuple(dict(row) for row in computed)
        with _leaderboard_cache_guard:
            _leaderboard_cache[key] = (time.monotonic() + cache_seconds, stored)
        return _copy_leaderboard_rows(stored)


def _leaderboard_layer(stmt, name, windows, contributor, timestamp, metrics):
    """Aggregate one scoring source once for the union and its detail join.

    When building a snapshot, compute every time window in the same pass over
    the source tables. Only the small per-contributor aggregates are expanded
    back into separate windows.
    """
    if windows is None:
        return stmt.cte(name).prefix_with("MATERIALIZED", dialect="postgresql")

    columns = [contributor.label("contributor_id")]
    for index, cutoff in enumerate(windows.values()):
        window_filter = timestamp >= cutoff if cutoff is not None else None
        presence = func.count() if window_filter is None else func.count(
            case((window_filter, 1))
        )
        columns.append(presence.label(f"w{index}_present"))
        for metric, value, condition, distinct in metrics:
            conditions = [c for c in (condition, window_filter) if c is not None]
            counted = case((and_(*conditions), value)) if conditions else value
            aggregate = (
                func.count(func.distinct(counted)) if distinct else func.count(counted)
            )
            columns.append(aggregate.label(f"w{index}_{metric}"))

    wide = (
        stmt.with_only_columns(*columns, maintain_column_froms=True)
        .cte(name + "_windows")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    parts = []
    for index, window in enumerate(windows):
        parts.append(
            select(
                cast(literal(window, type_=String()), String()).label("lb_window"),
                wide.c.contributor_id,
                *[
                    wide.c[f"w{index}_{metric}"].label(metric)
                    for metric, _, _, _ in metrics
                ],
            ).where(wide.c[f"w{index}_present"] > 0)
        )
    return (
        union_all(*parts)
        .cte(name)
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )


def leaderboard_snapshot_rows(
    session: Session,
    windows: dict[str, datetime | None],
    limit: int = 100,
) -> dict[str, list[dict]]:
    """Build all public leaderboard windows for one snapshot in a single pass."""
    if not windows:
        return {}
    boards: dict[str, list[dict]] = {window: [] for window in windows}
    _compute_leaderboard_rows(session, limit, windows=windows, boards=boards)
    return boards


def _compute_leaderboard_rows(
    session: Session,
    limit: int = 100,
    *,
    since: datetime | None = None,
    settings: Settings | None = None,
    windows: dict[str, datetime | None] | None = None,
    boards: dict[str, list[dict]] | None = None,
) -> list[dict]:
    resolved = _leaderboard_settings(settings)
    confirmed_match = Submission.in_confirmed_result.is_(True) & Paper.confirmed_at.is_not(None)
    # Public confirmed-paper credit matches /findings and /api/stats: a paper
    # whose confirmed items are all not_applicable is finished, but it is not
    # a public confirmed study.
    # Build the credited paper set once and reuse it for every window instead
    # of using a correlated EXISTS inside each distinct count.
    substantive = aliased(Item)
    credited_papers = (
        select(substantive.paper_id)
        .where(
            substantive.is_hidden_test.is_(False),
            substantive.confirmed_at.is_not(None),
            substantive.confirmed_label.in_(tuple(SUBSTANTIVE_LABELS)),
        )
        .distinct()
        .cte("leaderboard_credited_papers")
        .prefix_with("MATERIALIZED", dialect="postgresql")
    )
    confirmed_paper_match = confirmed_match & Item.paper_id.in_(
        select(credited_papers.c.paper_id)
    )
    layer1_filters = [
        Submission.voided_at.is_(None),
        Item.is_hidden_test.is_(False),
        Paper.public.is_(True),
        Paper.source != "calibration",
    ]
    if since is not None:
        layer1_filters.append(Submission.created_at >= since)
    layer1 = _leaderboard_layer(
        (
            select(
                Submission.contributor_id.label("contributor_id"),
                func.count(Submission.id).label("submissions"),
                func.count(case((confirmed_match, Submission.id))).label("confirmed_checks"),
                func.count(func.distinct(case((confirmed_paper_match, Item.paper_id)))).label(
                    "papers_helped"
                ),
            )
            .join(Item, Item.id == Submission.item_id)
            .join(Paper, Paper.id == Item.paper_id)
            .where(*layer1_filters)
            .group_by(Submission.contributor_id)
        ),
        "leaderboard_layer1",
        windows,
        Submission.contributor_id,
        Submission.created_at,
        [
            ("submissions", Submission.id, None, False),
            ("confirmed_checks", Submission.id, confirmed_match, False),
            ("papers_helped", Item.paper_id, confirmed_paper_match, True),
        ],
    )

    consensus_ids = _layer2_consensus_paper_ids(session, resolved)
    consensus_match = (
        PaperReview.paper_id.in_(consensus_ids) if consensus_ids else false()
    )
    layer2_filters = [
        PaperReview.voided_at.is_(None),
        Paper.public.is_(True),
    ]
    if since is not None:
        layer2_filters.append(PaperReview.created_at >= since)
    layer2 = _leaderboard_layer(
        (
            select(
                PaperReview.contributor_id.label("contributor_id"),
                func.count(PaperReview.id).label("layer2_reviews"),
                func.count(case((consensus_match, PaperReview.id))).label(
                    "layer2_consensus_reviews"
                ),
            )
            .join(Paper, Paper.id == PaperReview.paper_id)
            .where(*layer2_filters)
            .group_by(PaperReview.contributor_id)
        ),
        "leaderboard_layer2",
        windows,
        PaperReview.contributor_id,
        PaperReview.created_at,
        [
            ("layer2_reviews", PaperReview.id, None, False),
            ("layer2_consensus_reviews", PaperReview.id, consensus_match, False),
        ],
    )

    question_match = and_(
        Contribution.role == "raised_question",
        Contribution.target_type == "open_question",
        OpenQuestion.status == "accepted",
    )
    lead_public = and_(
        Contribution.target_type.in_(("lead", "finding")),
        Lead.status == "public",
    )
    proposed_match = and_(Contribution.role == "proposed_lead", lead_public)
    finding_match = and_(
        Contribution.role.in_(("reproduced", "extended", "challenged")),
        lead_public,
    )
    discovery_filters = [
        Contribution.corrects_id.is_(None),
        Contribution.role.in_(
            (
                "raised_question",
                "proposed_lead",
                "reproduced",
                "extended",
                "challenged",
            )
        ),
        or_(question_match, proposed_match, finding_match),
    ]
    if since is not None:
        discovery_filters.append(Contribution.created_at >= since)
    discovery = _leaderboard_layer(
        (
            select(
                Contribution.contributor_id.label("contributor_id"),
                func.count(case((question_match, Contribution.id))).label("raised_questions"),
                func.count(case((finding_match, Contribution.id))).label("discovery_findings"),
                func.count(case((proposed_match, Contribution.id))).label("public_leads"),
            )
            .outerjoin(
                OpenQuestion,
                and_(
                    Contribution.target_type == "open_question",
                    OpenQuestion.id == Contribution.target_id,
                ),
            )
            .outerjoin(
                Lead,
                and_(
                    Contribution.target_type.in_(("lead", "finding")),
                    Lead.id == Contribution.target_id,
                ),
            )
            .where(*discovery_filters)
            .group_by(Contribution.contributor_id)
        ),
        "leaderboard_discovery",
        windows,
        Contribution.contributor_id,
        Contribution.created_at,
        [
            ("raised_questions", Contribution.id, question_match, False),
            ("discovery_findings", Contribution.id, finding_match, False),
            ("public_leads", Contribution.id, proposed_match, False),
        ],
    )

    if windows is None:
        active = union(
            select(layer1.c.contributor_id),
            select(layer2.c.contributor_id),
            select(discovery.c.contributor_id),
        ).subquery()
    else:
        active = union(
            select(layer1.c.lb_window, layer1.c.contributor_id),
            select(layer2.c.lb_window, layer2.c.contributor_id),
            select(discovery.c.lb_window, discovery.c.contributor_id),
        ).subquery()

    submissions = func.coalesce(layer1.c.submissions, 0)
    confirmed_checks = func.coalesce(layer1.c.confirmed_checks, 0)
    papers_helped = func.coalesce(layer1.c.papers_helped, 0)
    layer2_reviews = func.coalesce(layer2.c.layer2_reviews, 0)
    layer2_consensus_reviews = func.coalesce(layer2.c.layer2_consensus_reviews, 0)
    raised_questions = func.coalesce(discovery.c.raised_questions, 0)
    discovery_findings = func.coalesce(discovery.c.discovery_findings, 0)
    public_leads = func.coalesce(discovery.c.public_leads, 0)
    discoveries = raised_questions + discovery_findings + public_leads
    score = (
        submissions * int(resolved.leaderboard_submission_points)
        + confirmed_checks * int(resolved.leaderboard_confirmed_check_points)
        + papers_helped * int(resolved.leaderboard_paper_helped_points)
        + layer2_reviews * int(resolved.leaderboard_layer2_review_points)
        + layer2_consensus_reviews * int(resolved.leaderboard_layer2_consensus_points)
        + raised_questions * int(resolved.leaderboard_raised_question_points)
        + discovery_findings * int(resolved.leaderboard_discovery_finding_points)
        + public_leads * int(resolved.leaderboard_public_lead_points)
    )
    display = func.coalesce(Contributor.github_login, Contributor.x_username)
    columns = [
        Contributor.id,
        Contributor.github_login,
        Contributor.x_username,
        Contributor.github_created_at,
        Contributor.x_created_at,
        Contributor.created_at,
        Contributor.test_total,
        Contributor.test_correct,
        submissions,
        confirmed_checks,
        papers_helped,
        layer2_reviews,
        layer2_consensus_reviews,
        raised_questions,
        discovery_findings,
        public_leads,
        discoveries,
        score,
    ]
    ordering = (
        score.desc(),
        confirmed_checks.desc(),
        submissions.desc(),
        display,
    )

    row_windows: list[str] = []
    if windows is None:
        query = select(*columns)
    else:
        query = select(
            active.c.lb_window.label("lb_window"),
            func.row_number()
            .over(partition_by=active.c.lb_window, order_by=ordering)
            .label("lb_rank"),
            *[column.label(f"lb_{index}") for index, column in enumerate(columns)],
        )
    query = query.select_from(active).join(
        Contributor, Contributor.id == active.c.contributor_id
    )
    for layer in (layer1, layer2, discovery):
        join = layer.c.contributor_id == Contributor.id
        if windows is not None:
            join = and_(join, layer.c.lb_window == active.c.lb_window)
        query = query.outerjoin(layer, join)
    if windows is None:
        rows = session.execute(query.order_by(*ordering).limit(limit)).all()
    else:
        ranked = query.subquery()
        fetched = session.execute(
            select(
                *[ranked.c[f"lb_{index}"] for index in range(len(columns))],
                ranked.c.lb_window,
            )
            .where(ranked.c.lb_rank <= limit)
            .order_by(ranked.c.lb_window, ranked.c.lb_rank)
        ).all()
        rows = [row[:-1] for row in fetched]
        row_windows = [row[-1] for row in fetched]
    result = []
    for (
        contributor_id,
        github_login,
        x_username,
        github_created_at,
        x_created_at,
        joined_at,
        test_total,
        test_correct,
        submitted,
        confirmed,
        helped,
        reviews_n,
        consensus_n,
        questions_n,
        findings_n,
        leads_n,
        discoveries_n,
        points,
    ) in rows:
        person = Contributor(
            id=contributor_id,
            github_login=github_login,
            x_username=x_username,
            github_created_at=github_created_at,
            x_created_at=x_created_at,
            created_at=joined_at,
        )
        accuracy = None
        if test_total >= 3:
            accuracy = round(test_correct / test_total, 4)
        submitted_n = int(submitted)
        confirmed_n = int(confirmed)
        helped_n = int(helped)
        layer2_n = int(reviews_n)
        consensus_reviews_n = int(consensus_n)
        raised_n = int(questions_n)
        finding_n = int(findings_n)
        lead_n = int(leads_n)
        discovery_n = int(discoveries_n)
        fallback = _leaderboard_score(
            submissions=submitted_n,
            confirmed_checks=confirmed_n,
            papers_helped=helped_n,
            layer2_reviews=layer2_n,
            layer2_consensus_reviews=consensus_reviews_n,
            raised_questions=raised_n,
            discovery_findings=finding_n,
            public_leads=lead_n,
            settings=resolved,
        )
        effective = account_created_at(person)
        result.append(
            {
                "login": display_login(person),
                "submissions": submitted_n,
                "confirmed_checks": confirmed_n,
                "papers_helped": helped_n,
                "layer2_reviews": layer2_n,
                "layer2_consensus_reviews": consensus_reviews_n,
                "raised_questions": raised_n,
                "discovery_findings": finding_n,
                "public_leads": lead_n,
                "discoveries": discovery_n,
                "score": int(points) if points is not None else fallback,
                "github_since": effective.year,
                "account_since": effective.year,
                "profile_url": profile_href(person),
                "avatar_url": avatar_href(person),
                "test_accuracy": accuracy,
            }
        )
    if boards is not None:
        for window, entry in zip(row_windows, result, strict=True):
            boards[window].append(entry)
    return result


def _release_session_for_io(session: Session) -> None:
    """Commit and release the connection so HTTP does not sit idle in a transaction."""
    session.commit()
    session.close()


def _paper_for_intake(session: Session, *, pmcid: str | None, doi: str | None) -> Paper | None:
    if pmcid:
        found = session.scalar(select(Paper).where(Paper.pmcid == pmcid))
        if found is not None:
            return found
    if doi:
        return session.scalar(select(Paper).where(Paper.doi == doi))
    return None


def _openalex_from_corpus(row) -> dict | None:
    """Rebuild a work record from corpus metadata already stored by backfill."""
    if row is None:
        return None
    work: dict = {}
    if row.openalex_id:
        work["id"] = row.openalex_id
    if row.cited_by_count is not None:
        work["cited_by_count"] = int(row.cited_by_count)
    if row.year is not None:
        work["publication_year"] = int(row.year)
    topics = row.topics_json if isinstance(row.topics_json, list) else None
    if topics:
        work["topics"] = topics
    if row.topic_field or row.topic_subfield:
        work["primary_topic"] = {
            "field": {
                "id": row.topic_field_id or "",
                "display_name": row.topic_field or "",
            },
            "subfield": {
                "id": row.topic_subfield_id or "",
                "display_name": row.topic_subfield or "",
            },
        }
    return work or None


def _corpus_xml_bytes(settings: Settings, xml_key: str | None) -> bytes | None:
    if not xml_key:
        return None
    from publicpapers.corpus.materialize import corpus_storage

    try:
        data = corpus_storage(settings).get_bytes(xml_key)
    except Exception:
        return None
    return data or None


def ingest_identifier(
    session: Session,
    storage: Storage,
    settings: Settings,
    *,
    pmcid: str | None,
    doi: str | None,
    url: str | None,
    client,
) -> Paper:
    """Fetch by PMCID, DOI, or an allowlisted URL. There is no file parameter.

    Identifier lookup uses a short transaction. External fetches run with the
    session released. A second short transaction stores the paper and returns
    the winner when another request stored the same paper first.
    """
    from publicpapers.checks.references import norm_doi
    from publicpapers.corpus.store import find_existing
    from publicpapers.db import WEB_IDLE_IN_TRANSACTION, apply_request_timeouts
    from publicpapers.intake.fetch import fetch_pmc_xml, openalex_work
    from publicpapers.intake.jats import parse_jats

    try:
        target = None
        wanted_doi = None
        if pmcid:
            target = normalize_pmcid(pmcid)
        elif doi:
            wanted_doi = norm_doi(doi)
            if not wanted_doi:
                raise ValueError("bad_doi")
        elif url:
            target = pmcid_from_allowed_url(url)
        else:
            raise ApiError(422, "identifier_required", "Send pmcid, doi, or url.")

        existing = _paper_for_intake(session, pmcid=target, doi=wanted_doi)
        if existing is not None:
            return existing

        corpus = find_existing(session, doi=wanted_doi, pmcid=target, pmid=None)
        corpus_xml_key = corpus.xml_key if corpus is not None else None
        corpus_openalex = _openalex_from_corpus(corpus)
        if corpus is not None:
            if target is None and corpus.pmcid:
                try:
                    target = normalize_pmcid(corpus.pmcid)
                except ValueError:
                    target = None
            if wanted_doi is None and corpus.doi:
                wanted_doi = corpus.doi
            if existing is None:
                existing = _paper_for_intake(session, pmcid=target, doi=wanted_doi)
                if existing is not None:
                    return existing
    except ApiError:
        raise
    except ValueError as exc:
        code = str(exc) if str(exc) in {"bad_pmcid", "bad_doi", "url_not_allowed", "url_has_no_pmcid", "not_jats"} else "bad_identifier"
        raise ApiError(422, code) from exc

    _release_session_for_io(session)
    corpus_xml = _corpus_xml_bytes(settings, corpus_xml_key)

    try:
        if target is None:
            if not wanted_doi:
                raise ApiError(422, "identifier_required", "Send pmcid, doi, or url.")
            target = pmcid_for_doi(client, wanted_doi, contact=settings.contact_email)
        xml = corpus_xml if corpus_xml is not None else fetch_pmc_xml(
            client, target, contact=settings.contact_email
        )
        parsed_doi = None
        try:
            parsed_doi = parse_jats(xml).doi
        except ValueError as exc:
            raise ApiError(422, "not_open_full_text", "That document is not open full text.") from exc
        openalex = corpus_openalex
        if openalex is None and parsed_doi:
            try:
                openalex = openalex_work(client, parsed_doi, contact=settings.contact_email)
            except UpstreamError:
                openalex = None
        apply_request_timeouts(session, idle=WEB_IDLE_IN_TRANSACTION)
        raced = _paper_for_intake(session, pmcid=target, doi=parsed_doi or wanted_doi)
        if raced is not None:
            return raced
        paper = ingest_xml(session, storage, pmcid=target, xml=xml, openalex=openalex)
    except ApiError:
        raise
    except NotOpenAccess as exc:
        raise ApiError(422, "not_open_full_text", "That document is not open full text.") from exc
    except VersionFixed as exc:
        raise ApiError(409, "version_fixed", "This document is already stored and the bytes differ.") from exc
    except DocumentTooLarge as exc:
        raise ApiError(422, "document_too_large") from exc
    except IntegrityError:
        session.rollback()
        winner = _paper_for_intake(session, pmcid=target, doi=wanted_doi)
        if winner is not None:
            return winner
        raise ApiError(503, "unavailable", "The database is busy. Retry shortly.")
    except UpstreamError as exc:
        raise ApiError(503, "upstream_unavailable") from exc
    except ValueError as exc:
        code = str(exc) if str(exc) in {"bad_pmcid", "bad_doi", "url_not_allowed", "url_has_no_pmcid", "not_jats"} else "bad_identifier"
        raise ApiError(422, code) from exc
    private_log(
        session,
        storage,
        kind="intake",
        paper_id=paper.id,
        payload={"pmcid": paper.pmcid, "doi": paper.doi, "content_hash": paper.content_hash},
    )
    return paper
