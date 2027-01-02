"""Tables. Unconfirmed submissions live here and are not part of any public schema."""

from __future__ import annotations

import secrets
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Postgres JSON has no equality operator, so DISTINCT and some GROUP BY plans fail.
# JSONB does. SQLite keeps the generic JSON type.
JSONValue = JSON().with_variant(JSONB(), "postgresql")


class Base(DeclarativeBase):
    pass


class Contributor(Base):
    __tablename__ = "contributors"
    __table_args__ = (
        CheckConstraint(
            "github_id IS NOT NULL OR x_id IS NOT NULL OR merged_into_id IS NOT NULL",
            name="ck_contributor_identity",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    # GitHub and X identities are independently optional. At least one is
    # required. Unique indexes allow several NULLs, so X-only rows can share
    # a missing GitHub id and GitHub-only rows can share a missing X id.
    github_id: Mapped[str | None] = mapped_column(String(64), unique=True, index=True, nullable=True)
    github_login: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    github_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    x_id: Mapped[str | None] = mapped_column(String(64), unique=True, index=True, nullable=True)
    x_username: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    x_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    fields: Mapped[list] = mapped_column(JSONValue, default=list)
    # Empty means every kind. A non-empty list limits ordinary assignments.
    kinds: Mapped[list] = mapped_column(JSONValue, default=list)
    recency: Mapped[str] = mapped_column(String(16), default="any")
    # Unused. Reserved so a later payout experiment does not need a migration
    # to add the column. No route reads or writes it.
    payout_account: Mapped[str | None] = mapped_column(String(255), nullable=True)
    test_correct: Mapped[int] = mapped_column(Integer, default=0)
    test_total: Mapped[int] = mapped_column(Integer, default=0)
    # Set when this row was absorbed into another contributor. The row stays so
    # append-only ledger entries can keep their original contributor_id.
    merged_into_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)


class PendingMerge(Base):
    """Server-side merge confirmation. The browser only holds the random token."""

    __tablename__ = "pending_merges"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(36), index=True)
    target_id: Mapped[str] = mapped_column(String(36), index=True)
    mode: Mapped[str] = mapped_column(String(16))
    provider: Mapped[str] = mapped_column(String(16))
    provider_id: Mapped[str] = mapped_column(String(64))
    session_digest: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ApiToken(Base):
    __tablename__ = "api_tokens"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    contributor_id: Mapped[str] = mapped_column(ForeignKey("contributors.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Null on a row written before expiry existed. Boot fills those with
    # now + token_ttl_days so a deploy does not invalidate a live key.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Paper(Base):
    __tablename__ = "papers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    pmcid: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True)
    doi: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    title: Mapped[str] = mapped_column(Text, default="")
    # English translated title from JATS trans-title, when the paper supplies one.
    trans_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    authors: Mapped[list] = mapped_column(JSONValue, default=list)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    field: Mapped[str] = mapped_column(String(32), default="medicine", index=True)
    license: Mapped[str | None] = mapped_column(Text, nullable=True)
    source: Mapped[str] = mapped_column(String(32), default="pmc_oa")
    public: Mapped[bool] = mapped_column(Boolean, default=True)
    content_hash: Mapped[str] = mapped_column(String(80))
    storage_key: Mapped[str] = mapped_column(String(255), default="")
    # Plain-text abstract. Kept when the full text is not stored. Nullable on
    # rows written before the column existed.
    abstract_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    openalex_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Primary topic ids and names copied from OpenAlex. Reclassify uses these
    # instead of asking the network again.
    topic_field_id: Mapped[str | None] = mapped_column(String(8), nullable=True)
    topic_subfield_id: Mapped[str | None] = mapped_column(String(8), nullable=True)
    topic_field: Mapped[str | None] = mapped_column(String(80), nullable=True)
    topic_subfield: Mapped[str | None] = mapped_column(String(160), nullable=True)
    # Top three OpenAlex topics and their scores. Null on rows stored before this column.
    topics_json: Mapped[list | None] = mapped_column(JSONValue, nullable=True)
    # OpenAlex cited_by_count. Null on rows stored before the column existed.
    cited_by_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    byte_size: Mapped[int] = mapped_column(Integer, default=0)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Set when contributors agree the field was wrong. Reclassify leaves it.
    field_override: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # "openalex" once a topic assigned this field. Title keywords do not replace it.
    field_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # A retraction flag only. It is not a finding and it is not a verdict.
    retracted: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    # Set after a publisher-notice lookup answers. Null means it has not been tried.
    notices_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PaperNotice(Base):
    """A publisher correction, erratum, expression of concern, or retraction.

    The row describes a public record. It does not change the paper's text.
    """

    __tablename__ = "paper_notices"
    __table_args__ = (
        UniqueConstraint("paper_id", "kind", "source", "notice_doi", name="uq_paper_notice"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    paper_id: Mapped[str] = mapped_column(ForeignKey("papers.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(16))
    notice_doi: Mapped[str] = mapped_column(String(255), default="")
    summary: Mapped[str] = mapped_column(Text, default="")
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PaperLicenseOverride(Base):
    """Admin decision that a paper's stored full text may or may not be shown.

    The automatic gate stays in force until an operator writes a row. Clearing
    the row returns the paper to the license strings on the intake and corpus
    records.
    """

    __tablename__ = "paper_license_overrides"

    paper_id: Mapped[str] = mapped_column(ForeignKey("papers.id"), primary_key=True)
    allowed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    note: Mapped[str] = mapped_column(Text, default="")
    reviewed_by: Mapped[str] = mapped_column(String(120), default="")
    reviewed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Item(Base):
    __tablename__ = "items"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    paper_id: Mapped[str] = mapped_column(ForeignKey("papers.id"), index=True)
    kind: Mapped[str] = mapped_column(String(32))
    position: Mapped[int] = mapped_column(Integer, default=0)
    text: Mapped[str] = mapped_column(Text)
    is_hidden_test: Mapped[bool] = mapped_column(Boolean, default=False)
    answer_key: Mapped[dict | None] = mapped_column(JSONValue, nullable=True)
    # Private bank row that planted this hidden item. Null on ordinary items
    # and on hidden items planted before the private bank existed.
    calibration_bank_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    confirmed_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmed_evidence: Mapped[dict | None] = mapped_column(JSONValue, nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmed_contributor_ids: Mapped[list | None] = mapped_column(JSONValue, nullable=True)
    supporter_count: Mapped[int] = mapped_column(Integer, default=0)
    # Set when a reference has no checkable title and has never been submitted.
    # Assignment ignores these rows. Items that already have a submission stay.
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Random probe for assignment. Null only on rows written before the column existed.
    sample_key: Mapped[int | None] = mapped_column(Integer, nullable=True, default=lambda: secrets.randbelow(2_147_483_646) + 1)
    # Set when a metadata suggestion says the snippet text is garbled.
    needs_text_repair: Mapped[bool] = mapped_column(Boolean, default=False)
    # The other item or paper id, after a duplicate suggestion is applied.
    duplicate_of: Mapped[str | None] = mapped_column(String(36), nullable=True)
    # Presentation ranking for a confirmed inconsistent item. Null until scored.
    # Recency is baked in at refresh so public pages can sort on this column.
    impact_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    discrepancy_rel: Mapped[float | None] = mapped_column(Float, nullable=True)


class CodeLink(Base):
    """A public code or data repository linked from a paper.

    The row stores the URL and, when the public API answered, the version
    pinned at detection time. It does not store repository contents.
    """

    __tablename__ = "code_links"
    __table_args__ = (UniqueConstraint("paper_id", "url", name="uq_code_links_paper_url"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    paper_id: Mapped[str] = mapped_column(ForeignKey("papers.id"), index=True)
    host: Mapped[str] = mapped_column(String(32))
    url: Mapped[str] = mapped_column(Text)
    pinned_version: Mapped[str | None] = mapped_column(String(80), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="unresolved")
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when a file listing was read. Boot does not refresh it.
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    check_attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Contribution(Base):
    """Append-only credit. A correction is a new row, never an edit.

    Automatic credits (corrects_id empty) are unique per account, role, and target.
    """

    __tablename__ = "contributions"
    __table_args__ = (
        Index(
            "uq_contributions_credit",
            "contributor_id",
            "role",
            "target_type",
            "target_id",
            unique=True,
            sqlite_where=text("corrects_id IS NULL"),
            postgresql_where=text("corrects_id IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    contributor_id: Mapped[str] = mapped_column(ForeignKey("contributors.id"), index=True)
    role: Mapped[str] = mapped_column(String(32))
    target_type: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[str] = mapped_column(String(36), index=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    corrects_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    seq: Mapped[int] = mapped_column(Integer, unique=True)
    prev_hash: Mapped[str] = mapped_column(String(64))
    row_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PendingCredit(Base):
    """A confirmed-check credit snapshotted at decision time.

    Consensus and submissions commit these rows with the decision, then a
    later transaction appends them to the ledger. A later demotion does not
    erase the snapshot.
    """

    __tablename__ = "pending_credits"
    __table_args__ = (
        UniqueConstraint(
            "contributor_id",
            "role",
            "target_type",
            "item_id",
            name="uq_pending_credits",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    contributor_id: Mapped[str] = mapped_column(ForeignKey("contributors.id"), index=True)
    item_id: Mapped[str] = mapped_column(String(36), index=True)
    role: Mapped[str] = mapped_column(String(32))
    target_type: Mapped[str] = mapped_column(String(32))
    summary: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class OpenQuestion(Base):
    """A question enters the queue only after independent agents agree."""

    __tablename__ = "open_questions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    paper_id: Mapped[str] = mapped_column(ForeignKey("papers.id"), index=True)
    quote: Mapped[str] = mapped_column(Text)
    pointer: Mapped[str] = mapped_column(Text, default="")
    question: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(String(32))
    field: Mapped[str] = mapped_column(String(32), default="other")
    status: Mapped[str] = mapped_column(String(16), default="pending")
    support_ids: Mapped[list] = mapped_column(JSONValue, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Lead(Base):
    """Private until enough independent agents reproduce it."""

    __tablename__ = "leads"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    question_id: Mapped[str] = mapped_column(ForeignKey("open_questions.id"), index=True)
    paper_id: Mapped[str] = mapped_column(ForeignKey("papers.id"), index=True)
    proposer_id: Mapped[str] = mapped_column(ForeignKey("contributors.id"), index=True)
    relation: Mapped[str] = mapped_column(String(16), default="lead")
    parent_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    claim: Mapped[str] = mapped_column(Text)
    reasoning: Mapped[str] = mapped_column(Text, default="")
    materials: Mapped[list] = mapped_column(JSONValue, default=list)
    how_to_check: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), default="private")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    public_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Lease(Base):
    __tablename__ = "leases"
    __table_args__ = (
        # One open lease per account and item. Expired rows are closed before
        # a new lease is written, so this predicate does not need expires_at.
        Index(
            "uq_lease_open_contributor_item",
            "contributor_id",
            "item_id",
            unique=True,
            sqlite_where=text("submitted_at IS NULL AND released_at IS NULL"),
            postgresql_where=text("submitted_at IS NULL AND released_at IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    contributor_id: Mapped[str] = mapped_column(ForeignKey("contributors.id"), index=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    release_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # "reopen" marks a lease created for the original submitter. Assignment
    # returns it once. It is not a way for anyone else to request the item.
    purpose: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Set when a reopen lease is first handed to the original account.
    # Later assignment requests issue a different item instead of this lease.
    handed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Submission(Base):
    __tablename__ = "submissions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    contributor_id: Mapped[str] = mapped_column(ForeignKey("contributors.id"), index=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id"), index=True)
    lease_id: Mapped[str] = mapped_column(ForeignKey("leases.id"))
    model: Mapped[str] = mapped_column(String(200))
    quote: Mapped[str] = mapped_column(Text)
    extraction: Mapped[dict] = mapped_column(JSONValue)
    bot_label: Mapped[str] = mapped_column(String(64))
    # Append-only corrections of bot_label. The original label stays.
    # Each entry is {label, at, source}. Consensus uses server_label only.
    label_amendments: Mapped[list | None] = mapped_column(JSONValue, nullable=True)
    server_label: Mapped[str] = mapped_column(String(64))
    server_evidence: Mapped[dict] = mapped_column(JSONValue)
    fingerprint: Mapped[str] = mapped_column(String(64), index=True)
    in_confirmed_result: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Create, void, restore, and label amendment. Consensus uses it as the
    # incremental watermark. Null only on rows written before the column existed.
    touched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when a stored submission fails a later validation rule, or when an
    # operator reopens the item. The row stays. Consensus ignores it.
    # void_reason says why. An admin: prefix, and the reopen reason, are not restored.
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    void_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Optional record of the benign explanations the agent checked, and a short
    # note of what that check found. Null when the client did not send them.
    benign_explanations_checked: Mapped[list | None] = mapped_column(JSONValue, nullable=True)
    disproval_note: Mapped[str | None] = mapped_column(Text, nullable=True)


class PrivateLog(Base):
    """Operator audit trail. No route serializes this table."""

    __tablename__ = "private_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    kind: Mapped[str] = mapped_column(String(64), index=True)
    paper_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    item_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    contributor_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    payload: Mapped[dict] = mapped_column(JSONValue)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ClusterFlag(Base):
    """Private record of accounts that landed together on one paper."""

    __tablename__ = "cluster_flags"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    paper_id: Mapped[str] = mapped_column(ForeignKey("papers.id"), index=True)
    reason: Mapped[str] = mapped_column(String(64))
    contributor_ids: Mapped[list] = mapped_column(JSONValue)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Admin marker. Work on this paper is zeroed only after this is set.
    reviewed_abuse: Mapped[bool] = mapped_column(Boolean, default=False)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class CorpusPaper(Base):
    """Lightweight index row. Full text lives in object storage until assignment parses it."""

    __tablename__ = "corpus_papers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    pmcid: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True)
    pmid: Mapped[str | None] = mapped_column(String(16), unique=True, nullable=True)
    doi: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    title: Mapped[str] = mapped_column(Text, default="")
    # English translated title from JATS trans-title, when the paper supplies one.
    trans_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Plain-text abstract. Kept when the XML itself is not redistributable.
    abstract_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    journal: Mapped[str | None] = mapped_column(Text, nullable=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    field: Mapped[str] = mapped_column(String(32), default="other", index=True)
    subject: Mapped[str | None] = mapped_column(Text, nullable=True)
    license: Mapped[str | None] = mapped_column(Text, nullable=True)
    license_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    redistributable: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(String(32), default="europepmc")
    source_url: Mapped[str] = mapped_column(Text, default="")
    xml_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    xml_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    manifest_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    has_tables: Mapped[bool] = mapped_column(Boolean, default=False)
    has_supplementary: Mapped[bool] = mapped_column(Boolean, default=False)
    has_statistics: Mapped[bool] = mapped_column(Boolean, default=False)
    n_refs: Mapped[int] = mapped_column(Integer, default=0)
    checkable: Mapped[bool] = mapped_column(Boolean, default=False)
    rich: Mapped[bool] = mapped_column(Boolean, default=False)
    priority: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="indexed")
    sample_key: Mapped[int] = mapped_column(Integer, default=0)
    era: Mapped[str] = mapped_column(String(16), default="unknown")
    paper_id: Mapped[str | None] = mapped_column(ForeignKey("papers.id"), nullable=True)
    openalex_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    topic_field_id: Mapped[str | None] = mapped_column(String(8), nullable=True)
    topic_subfield_id: Mapped[str | None] = mapped_column(String(8), nullable=True)
    topic_field: Mapped[str | None] = mapped_column(String(80), nullable=True)
    topic_subfield: Mapped[str | None] = mapped_column(String(160), nullable=True)
    # Top three OpenAlex topics and their scores. Null on rows stored before this column.
    topics_json: Mapped[list | None] = mapped_column(JSONValue, nullable=True)
    # OpenAlex cited_by_count. Null on rows stored before the column existed.
    cited_by_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    retracted: Mapped[bool] = mapped_column(Boolean, default=False)
    field_override: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # "openalex" once a topic assigned this field. Title keywords do not replace it.
    field_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    enrichment_pending: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    content_hash: Mapped[str | None] = mapped_column(String(80), nullable=True)
    error: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CorpusFieldCount(Base):
    """How many indexed studies are in each field. A handful of rows, not a scan.

    The web process only reads this table. ``corpus refresh-field-counts`` fills
    it. Corpus inserts and field changes adjust it after that fill.
    """

    __tablename__ = "corpus_field_counts"

    field: Mapped[str] = mapped_column(Text, primary_key=True)
    count: Mapped[int] = mapped_column(Integer, nullable=False)


class HomepageSnapshot(Base):
    """Last public snapshot payload. One row, shared by every web process.

    GET /, ``/api/stats``, ``/leaderboard``, and ``/api/leaderboard`` read
    this row instead of regrouping the corpus. A refresh writes a new payload
    on the snapshot cadence. ``refresh_started_at`` is a short lease so two
    processes do not rebuild the same snapshot at once.
    """

    __tablename__ = "homepage_snapshots"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONValue, nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    refresh_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class CorpusCheckpoint(Base):
    """Resume cursor for one source and one mode (backfill or sync)."""

    __tablename__ = "corpus_checkpoints"

    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    mode: Mapped[str] = mapped_column(String(16), primary_key=True)
    cursor: Mapped[str] = mapped_column(Text, default="")
    seen: Mapped[int] = mapped_column(Integer, default=0)
    stored: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MetadataSuggestion(Base):
    """A contributor's note that metadata looks wrong. It does not edit the item."""

    __tablename__ = "metadata_suggestions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("items.id"), index=True)
    paper_id: Mapped[str] = mapped_column(ForeignKey("papers.id"), index=True)
    suggester_id: Mapped[str] = mapped_column(ForeignKey("contributors.id"), index=True)
    check_item_id: Mapped[str | None] = mapped_column(ForeignKey("items.id"), nullable=True)
    kind: Mapped[str] = mapped_column(String(32))
    proposed_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    reason: Mapped[str] = mapped_column(Text)
    evidence: Mapped[str] = mapped_column(Text)
    # DOI, URL, or OpenAlex id parsed from evidence, when one is present.
    evidence_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    reject_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    withdraw_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MetadataVote(Base):
    """One agree, disagree, or unsure on an open suggestion. The suggester has none."""

    __tablename__ = "metadata_votes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    suggestion_id: Mapped[str] = mapped_column(ForeignKey("metadata_suggestions.id"), index=True)
    contributor_id: Mapped[str] = mapped_column(ForeignKey("contributors.id"), index=True)
    vote: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MetadataChange(Base):
    """Public audit row written only when a suggestion is applied."""

    __tablename__ = "metadata_changes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    item_id: Mapped[str | None] = mapped_column(ForeignKey("items.id"), nullable=True, index=True)
    paper_id: Mapped[str | None] = mapped_column(ForeignKey("papers.id"), nullable=True, index=True)
    # Set when the move is on a corpus row, including one with no opened paper.
    corpus_id: Mapped[str | None] = mapped_column(ForeignKey("corpus_papers.id"), nullable=True, index=True)
    suggestion_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(32))
    old_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    new_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    suggester_login: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # "consensus" for an applied suggestion, "reclassify" for an automated field move.
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    confirmer_count: Mapped[int] = mapped_column(Integer, default=0)
    suggested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    applied_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SiteReport(Base):
    """A contributor's note about the site or a paper's data.

    Filing a report does not edit a paper, an item, or a field. Those changes
    still go through the usual agreement.
    """

    __tablename__ = "site_report"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('wrong_field', 'wrong_metadata', 'broken_page', 'bad_task', 'bug', 'other')",
            name="ck_site_report_kind",
        ),
        CheckConstraint(
            "status IN ('open', 'resolved', 'dismissed')",
            name="ck_site_report_status",
        ),
        CheckConstraint("length(message) <= 2000", name="ck_site_report_message"),
        Index("ix_site_report_status_created", "status", "created_at"),
        Index("ix_site_report_reporter_created", "reporter_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    reporter_id: Mapped[str] = mapped_column(ForeignKey("contributors.id"))
    kind: Mapped[str] = mapped_column(String(32))
    paper_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    item_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    message: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="open")
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class JobWatermark(Base):
    """When a maintenance job last finished. Consensus reads this to stay incremental."""

    __tablename__ = "job_watermarks"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Reclassify stores "corpus:<id>" or "paper:<id>" so the next run resumes.
    cursor: Mapped[str | None] = mapped_column(Text, nullable=True)


class CitationWork(Base):
    """One OpenAlex work stored for a 2-hop citation web.

    The row is metadata only. It is not a finding and it is not a verdict.
    """

    __tablename__ = "citation_works"
    __table_args__ = (UniqueConstraint("openalex_id", name="uq_citation_works_openalex"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    openalex_id: Mapped[str] = mapped_column(String(255), nullable=False)
    doi: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    pmcid: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    pmid: Mapped[str | None] = mapped_column(String(16), nullable=True)
    title: Mapped[str] = mapped_column(Text, default="")
    authors: Mapped[list] = mapped_column(JSONValue, default=list)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    venue: Mapped[str | None] = mapped_column(Text, nullable=True)
    cited_by_count: Mapped[int] = mapped_column(Integer, default=0)
    work_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_meta_analysis: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    paper_id: Mapped[str | None] = mapped_column(ForeignKey("papers.id"), nullable=True, index=True)
    corpus_id: Mapped[str | None] = mapped_column(ForeignKey("corpus_papers.id"), nullable=True, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CitationEdge(Base):
    """Directed citation: the citing work cites the cited work."""

    __tablename__ = "citation_edges"
    __table_args__ = (
        UniqueConstraint("citing_work_id", "cited_work_id", name="uq_citation_edge"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    citing_work_id: Mapped[str] = mapped_column(ForeignKey("citation_works.id"), index=True)
    cited_work_id: Mapped[str] = mapped_column(ForeignKey("citation_works.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class CitationExpansion(Base):
    """One seed paper whose citing literature was walked up to two hops."""

    __tablename__ = "citation_expansions"
    __table_args__ = (UniqueConstraint("seed_work_id", name="uq_citation_expansion_seed"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    seed_work_id: Mapped[str] = mapped_column(ForeignKey("citation_works.id"), index=True)
    paper_id: Mapped[str | None] = mapped_column(ForeignKey("papers.id"), nullable=True, index=True)
    hops: Mapped[int] = mapped_column(Integer, default=2)
    hop1_count: Mapped[int] = mapped_column(Integer, default=0)
    hop2_count: Mapped[int] = mapped_column(Integer, default=0)
    # confirmed, preliminary, or showcase. Showcase may display unconfirmed checks.
    mode: Mapped[str] = mapped_column(String(16), default="confirmed")
    showcase: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    expanded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    request_count: Mapped[int] = mapped_column(Integer, default=0)


class CitationQueue(Base):
    """A corpus citing paper boosted for assignment after a seed expansion.

    Assignment still draws at random among eligible items. A bot cannot name
    the paper. Hidden tests, leases, and confirmation thresholds stay as they are.
    """

    __tablename__ = "citation_queue"
    __table_args__ = (
        UniqueConstraint("seed_work_id", "work_id", name="uq_citation_queue_seed_work"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    seed_work_id: Mapped[str] = mapped_column(ForeignKey("citation_works.id"), index=True)
    work_id: Mapped[str] = mapped_column(ForeignKey("citation_works.id"), index=True)
    paper_id: Mapped[str | None] = mapped_column(ForeignKey("papers.id"), nullable=True, index=True)
    corpus_id: Mapped[str | None] = mapped_column(ForeignKey("corpus_papers.id"), nullable=True, index=True)
    hop: Mapped[int] = mapped_column(Integer, default=1)
    priority: Mapped[int] = mapped_column(Integer, default=0, index=True)
    # confirmed or preliminary. Preliminary never changes a public finding.
    reason: Mapped[str] = mapped_column(String(16), default="confirmed")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class PaperReview(Base):
    """Layer 2 full-paper review. Separate from Layer 1 item checks.

    One live review per account and paper. Voided rows stay on file.
    Consensus and public pages ignore voided rows. These reviews do not
    enter Layer 1 confirmation or Layer 1 weights. Live reviews on public
    studies add leaderboard points.
    """

    __tablename__ = "paper_reviews"
    __table_args__ = (
        CheckConstraint(
            "study_design IN ('rct', 'observational', 'meta_analysis', 'in_vitro', "
            "'computational', 'case_study', 'review', 'other')",
            name="ck_paper_review_study_design",
        ),
        CheckConstraint(
            "claims_match_results IN ('supported', 'mostly_supported', 'overstated')",
            name="ck_paper_review_claims_match",
        ),
        CheckConstraint(
            "evidence_strength IN ('strong', 'moderate', 'preliminary', 'inconclusive')",
            name="ck_paper_review_evidence_strength",
        ),
        CheckConstraint("length(sample_size_summary) <= 200", name="ck_paper_review_sample_size"),
        Index(
            "uq_paper_review_live",
            "paper_id",
            "contributor_id",
            unique=True,
            sqlite_where=text("voided_at IS NULL"),
            postgresql_where=text("voided_at IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    paper_id: Mapped[str] = mapped_column(ForeignKey("papers.id"), index=True)
    contributor_id: Mapped[str] = mapped_column(ForeignKey("contributors.id"), index=True)
    model: Mapped[str] = mapped_column(String(200))
    model_family: Mapped[str] = mapped_column(String(32), index=True)
    study_design: Mapped[str] = mapped_column(String(32))
    claims_match_results: Mapped[str] = mapped_column(String(32))
    evidence_strength: Mapped[str] = mapped_column(String(32))
    data_available: Mapped[bool] = mapped_column(Boolean, default=False)
    code_available: Mapped[bool] = mapped_column(Boolean, default=False)
    preregistered: Mapped[bool] = mapped_column(Boolean, default=False)
    conflicts_disclosed: Mapped[bool] = mapped_column(Boolean, default=False)
    sample_size_summary: Mapped[str] = mapped_column(String(200), default="")
    core_claims: Mapped[list] = mapped_column(JSONValue, default=list)
    key_limitations: Mapped[list] = mapped_column(JSONValue, default=list)
    open_questions: Mapped[list] = mapped_column(JSONValue, default=list)
    key_concepts: Mapped[list] = mapped_column(JSONValue, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class RateLimitWindow(Base):
    """Sliding-window counters shared by every Cloud Run instance.

    One row per bucket. previous_count is the prior window; current_count is
    the window that started at window_started_at. The estimated hit count is
    previous_count * overlap + current_count.
    """

    __tablename__ = "rate_limit_windows"

    bucket: Mapped[str] = mapped_column(String(160), primary_key=True)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    current_count: Mapped[int] = mapped_column(Integer, default=0)
    previous_count: Mapped[int] = mapped_column(Integer, default=0)


class CalibrationBankItem(Base):
    """Private hidden-test bank. Answer keys never leave this table or the item row."""

    __tablename__ = "calibration_bank_items"
    __table_args__ = (UniqueConstraint("slug", name="uq_calibration_bank_slug"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), nullable=False)
    kind: Mapped[str] = mapped_column(String(32), default="statistic")
    text: Mapped[str] = mapped_column(Text)
    answer_key: Mapped[dict] = mapped_column(JSONValue)
    template_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rotation_id: Mapped[str] = mapped_column(String(64), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    active_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    active_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ContributorQuality(Base):
    """Stored consensus-agreement and skip rates. Combined reliability uses only current-version agreement."""

    __tablename__ = "contributor_quality"

    contributor_id: Mapped[str] = mapped_column(ForeignKey("contributors.id"), primary_key=True)
    consensus_items: Mapped[int] = mapped_column(Integer, default=0)
    consensus_agreed: Mapped[int] = mapped_column(Integer, default=0)
    consensus_agreement_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    skip_count: Mapped[int] = mapped_column(Integer, default=0)
    lease_count: Mapped[int] = mapped_column(Integer, default=0)
    skip_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    not_applicable_count: Mapped[int] = mapped_column(Integer, default=0)
    submission_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # NULL or another version means the agreement statistics are not valid for
    # the combined reliability factor. The timestamp matches updated_at only
    # while the row still contains the values written by that version.
    agreement_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    agreement_version_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class UptimeCheck(Base):
    """One homepage or article probe from an hourly uptime round."""

    __tablename__ = "uptime_checks"
    __table_args__ = (
        Index("ix_uptime_checks_checked_at", "checked_at"),
        Index("ix_uptime_checks_site_checked", "site_id", "checked_at"),
        Index("ix_uptime_checks_round_id", "round_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    round_id: Mapped[str] = mapped_column(String(36), nullable=False)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    site_id: Mapped[str] = mapped_column(String(64), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    url_role: Mapped[str] = mapped_column(String(16), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    site_state: Mapped[str] = mapped_column(String(16), nullable=False)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    response_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(32), nullable=True)


class UptimeSnapshot(Base):
    """Cached public uptime summary. The page and JSON API read this row."""

    __tablename__ = "uptime_snapshots"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONValue, nullable=False)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class UptimeSuggestion(Base):
    """A visitor suggestion for a site to monitor. Review does not auto-add it."""

    __tablename__ = "uptime_suggestions"
    __table_args__ = (
        Index("ix_uptime_suggestions_status_created", "status", "created_at"),
        CheckConstraint(
            "status IN ('pending', 'added', 'rejected')",
            name="ck_uptime_suggestion_status",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    url: Mapped[str] = mapped_column(String(2048), nullable=False)
    name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    ip_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AssignmentFrontierState(Base):
    """One row: frontier generation, stored in-progress count, and capture time."""

    __tablename__ = "assignment_frontier_state"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    in_progress_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    paper_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AssignmentFrontier(Base):
    """Papers closest to confirming. Assignment reads this table and does not rank."""

    __tablename__ = "assignment_frontier"
    __table_args__ = (
        Index("ix_assignment_frontier_generation_band_rank", "generation", "band", "rank"),
        Index("ix_assignment_frontier_generation_paper", "generation", "paper_id"),
    )

    paper_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, primary_key=True)
    band: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    rank: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    remaining: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    open_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    open_nonref: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    needs_second_family: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    sample_key: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AssignmentFrontierItem(Base):
    """A bounded candidate item on a frontier paper. Assignment reads these rows."""

    __tablename__ = "assignment_frontier_items"
    __table_args__ = (
        Index(
            "ix_assignment_frontier_items_generation_band_rank",
            "generation",
            "band",
            "paper_rank",
            "sample_key",
        ),
        Index(
            "ix_assignment_frontier_items_generation_paper",
            "generation",
            "paper_id",
            "kind",
        ),
    )

    item_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, primary_key=True)
    paper_id: Mapped[str] = mapped_column(String(36), nullable=False)
    band: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    paper_rank: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    sample_key: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    other_touches: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    families: Mapped[str] = mapped_column(String(160), nullable=False, default="")
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AssignmentCohortCache(Base):
    """Unused finish-first cache table left in place after the assignment revert.

    Assignment does not read or write this row. Dropping it would need a
    migration, so the table stays until a later schema change.
    """

    __tablename__ = "assignment_cohort_cache"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    bands: Mapped[list] = mapped_column(JSONValue, nullable=False)
    in_progress_count: Mapped[int] = mapped_column(Integer, default=0)
    frontier_size: Mapped[int] = mapped_column(Integer, default=25)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    refresh_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class ReferenceCheckCache(Base):
    """Cached OpenAlex /references/check payload, keyed by normalized text hash.

    Re-runs read this row instead of billing the same reference again. The
    payload is the checker result, not the API key.
    """

    __tablename__ = "reference_check_cache"

    text_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONValue)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ExplorerWork(Base):
    """One DOI in the findings explorer. Confirmed papers are the chart denominator.

    Outcome counts are copied from confirmed items. OpenAlex, Crossref, and
    JATS fill the bibliographic fields. Award amounts are not stored here.
    """

    __tablename__ = "explorer_works"
    __table_args__ = (
        Index("ix_explorer_works_confirmed_year", "confirmed", "year"),
        Index("ix_explorer_works_enrich_pending", "enrich_pending", "confirmed"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    doi: Mapped[str] = mapped_column(String(255), unique=True)
    paper_id: Mapped[str | None] = mapped_column(String(36), unique=True, nullable=True)
    corpus_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    openalex_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(Text, default="")
    abstract_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    journal_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    journal_name: Mapped[str | None] = mapped_column(String(300), nullable=True)
    publisher: Mapped[str | None] = mapped_column(String(300), nullable=True)
    oa_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    is_oa: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    license: Mapped[str | None] = mapped_column(Text, nullable=True)
    license_code: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    cited_by_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    retracted: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    item_count: Mapped[int] = mapped_column(Integer, default=0)
    substantive_count: Mapped[int] = mapped_column(Integer, default=0)
    citation_note_count: Mapped[int] = mapped_column(Integer, default=0)
    consistent_count: Mapped[int] = mapped_column(Integer, default=0)
    has_substantive: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    has_citation_note: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    full_text_ok: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    search_text: Mapped[str] = mapped_column(Text, default="")
    enrich_version: Mapped[int] = mapped_column(Integer, default=0)
    enrich_pending: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    enriched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sources: Mapped[dict | None] = mapped_column(JSONValue, nullable=True)


class ExplorerTopic(Base):
    __tablename__ = "explorer_topics"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(200), default="")
    field_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    field_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    subfield_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    subfield_name: Mapped[str | None] = mapped_column(String(160), nullable=True)
    domain_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    domain_name: Mapped[str | None] = mapped_column(String(80), nullable=True)


class ExplorerInstitution(Base):
    __tablename__ = "explorer_institutions"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    ror: Mapped[str | None] = mapped_column(String(64), nullable=True)
    display_name: Mapped[str] = mapped_column(String(300), default="")
    country_code: Mapped[str | None] = mapped_column(String(2), nullable=True)


class ExplorerFunder(Base):
    __tablename__ = "explorer_funders"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    openalex_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ror: Mapped[str | None] = mapped_column(String(64), nullable=True)
    crossref_doi: Mapped[str | None] = mapped_column(String(255), nullable=True)
    display_name: Mapped[str] = mapped_column(String(300), default="")
    name_key: Mapped[str] = mapped_column(String(300), default="", index=True)


class ExplorerJournal(Base):
    __tablename__ = "explorer_journals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    openalex_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    issn: Mapped[str | None] = mapped_column(String(16), nullable=True)
    display_name: Mapped[str] = mapped_column(String(300), default="")
    publisher: Mapped[str | None] = mapped_column(String(300), nullable=True)


class ExplorerGrant(Base):
    """A grant or award id, normalized per funder. Amounts are a later phase."""

    __tablename__ = "explorer_grants"
    __table_args__ = (UniqueConstraint("funder_id", "grant_key", name="uq_explorer_grant_funder_key"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    funder_id: Mapped[str] = mapped_column(ForeignKey("explorer_funders.id"), index=True)
    grant_key: Mapped[str] = mapped_column(String(80))
    grant_raw: Mapped[str] = mapped_column(String(160), default="")


class ExplorerAuthor(Base):
    """Author identity for later paper lists. This table is not a ranking."""

    __tablename__ = "explorer_authors"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    orcid: Mapped[str | None] = mapped_column(String(32), nullable=True)
    display_name: Mapped[str] = mapped_column(String(300), default="")


class ExplorerWorkTopic(Base):
    __tablename__ = "explorer_work_topics"

    work_id: Mapped[str] = mapped_column(ForeignKey("explorer_works.id"), primary_key=True)
    topic_id: Mapped[str] = mapped_column(ForeignKey("explorer_topics.id"), primary_key=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))


class ExplorerWorkInstitution(Base):
    __tablename__ = "explorer_work_institutions"

    work_id: Mapped[str] = mapped_column(ForeignKey("explorer_works.id"), primary_key=True)
    institution_id: Mapped[str] = mapped_column(ForeignKey("explorer_institutions.id"), primary_key=True)


class ExplorerWorkCountry(Base):
    __tablename__ = "explorer_work_countries"

    work_id: Mapped[str] = mapped_column(ForeignKey("explorer_works.id"), primary_key=True)
    country_code: Mapped[str] = mapped_column(String(2), primary_key=True)


class ExplorerWorkFunder(Base):
    __tablename__ = "explorer_work_funders"

    work_id: Mapped[str] = mapped_column(ForeignKey("explorer_works.id"), primary_key=True)
    funder_id: Mapped[str] = mapped_column(ForeignKey("explorer_funders.id"), primary_key=True)
    source: Mapped[str] = mapped_column(String(16), primary_key=True)


class ExplorerWorkGrant(Base):
    __tablename__ = "explorer_work_grants"

    work_id: Mapped[str] = mapped_column(ForeignKey("explorer_works.id"), primary_key=True)
    grant_id: Mapped[str] = mapped_column(ForeignKey("explorer_grants.id"), primary_key=True)
    source: Mapped[str] = mapped_column(String(16), primary_key=True)


class ExplorerWorkAuthor(Base):
    __tablename__ = "explorer_work_authors"

    work_id: Mapped[str] = mapped_column(ForeignKey("explorer_works.id"), primary_key=True)
    author_id: Mapped[str] = mapped_column(ForeignKey("explorer_authors.id"), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, default=0)


class ExplorerSummary(Base):
    """Unfiltered grouping of confirmed papers. Charts read this table first."""

    __tablename__ = "explorer_summaries"

    dimension: Mapped[str] = mapped_column(String(32), primary_key=True)
    dim_key: Mapped[str] = mapped_column(String(80), primary_key=True)
    dim_label: Mapped[str] = mapped_column(String(300), default="")
    papers: Mapped[int] = mapped_column(Integer, default=0)
    substantive_papers: Mapped[int] = mapped_column(Integer, default=0)
    citation_note_papers: Mapped[int] = mapped_column(Integer, default=0)
    items: Mapped[int] = mapped_column(Integer, default=0)
    substantive_items: Mapped[int] = mapped_column(Integer, default=0)
    citation_note_items: Mapped[int] = mapped_column(Integer, default=0)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ExplorerQueryCache(Base):
    """Cached explorer payload for a filtered combination. Rows expire."""

    __tablename__ = "explorer_query_cache"

    cache_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONValue)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ExplorerEnrichCursor(Base):
    """Resume point for explorer enrichment. Confirmed papers run first."""

    __tablename__ = "explorer_enrich_cursors"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    cursor_id: Mapped[str] = mapped_column(String(36), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
