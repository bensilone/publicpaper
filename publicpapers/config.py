"""Runtime settings. Environment variables use the PUBLICPAPERS_ prefix."""

from __future__ import annotations

from functools import lru_cache
from urllib.parse import urlparse

# The public site. Override with PUBLICPAPERS_PUBLIC_BASE_URL when the
# Cloud Run host is still the one in use.
CANONICAL_ORIGIN = "https://publicpaper.org"

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# Consensus. One full-weight touch is a GitHub account at least 90 days old
# whose reliability factor is 1. Age uses three steps:
# under 30 days 0.5, or 0.7 after 3 hidden test items at 80% accuracy or
# better; 30–89 days 0.8; and 90 days or older 1.0.
# A flag needs more agreement than a clean pass. The flag default sits
# at the floor of the 4–7 band.
CLEAN_PASS_WEIGHT = 3.0
FLAG_WEIGHT_MIN = 4.0
FLAG_WEIGHT_MAX = 7.0
FLAG_WEIGHT = 4.0

assert FLAG_WEIGHT_MIN <= FLAG_WEIGHT <= FLAG_WEIGHT_MAX


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PUBLICPAPERS_",
        extra="ignore",
        protected_namespaces=(),
    )

    database_url: str = "sqlite+pysqlite:///./data/publicpapers.db"
    storage_backend: str = "local"
    storage_dir: str = "./data"
    gcs_bucket: str = ""
    # Separate private bucket for the bulk corpus. Empty uses gcs_bucket, or
    # storage_dir/corpus when the backend is local.
    corpus_bucket: str = ""
    # Corpus papers open when this account has no eligible open item left.
    # While open papers remain, ordinary draws stay on those papers first.
    corpus_open_rate: float = 0.05
    # Share of ordinary confirmation draws that stay inside the active working
    # cohort. 1.0 keeps those draws on the cohort whenever it still has an
    # eligible item for this account. A miss falls back to the open pool.
    frontier_assignment_rate: float = 1.0
    # Finish-first assignment reads a precomputed frontier table. Off uses
    # the random sample_key path only. Empty or stale tables also fall back.
    # PUBLICPAPERS_FRONTIER_ASSIGNMENT overrides this.
    frontier_assignment: bool = True
    # Share of confirmation draws that skip the frontier and use the existing
    # random assignment path. PUBLICPAPERS_FRONTIER_RANDOM_SHARE overrides this.
    frontier_random_share: float = 0.20
    # Papers stored in assignment_frontier. Assignment reads a bounded slice.
    frontier_table_size: int = 2000
    # Seconds before a stored frontier is treated as stale. Assignment then
    # falls back to the random path and does not refresh on the request.
    frontier_max_age_seconds: int = 10800
    # In-progress paper cap. 0 leaves the cap off. The check uses the stored
    # count only. PUBLICPAPERS_OPEN_PAPER_CAP overrides this.
    open_paper_cap: int = 0
    # Active working cohort: open papers with the most progress. Ordinary
    # checks concentrate here so papers can finish. Raise
    # PUBLICPAPERS_ACTIVE_FRONTIER_SIZE later without a code change.
    active_frontier_size: int = 25
    # Seconds to reuse the ranked cohort ids. The ranking aggregates every
    # open paper, so assignment reuses the last result. 0 or less disables
    # the cache. PUBLICPAPERS_FRONTIER_CACHE_TTL_SECONDS overrides this.
    frontier_cache_ttl_seconds: float = 60.0
    # A topic or citation-tier filter is used only when at least this many
    # matching papers exist in the open pool and unopened corpus. A smaller
    # bucket is widened so the draw cannot land on a targetable handful.
    min_filter_pool_size: int = 200
    # Share of assignments that are discovery work. The rest stay confirmation.
    # Reproduction is preferred inside the discovery share.
    discovery_rate: float = 0.30
    public_base_url: str = CANONICAL_ORIGIN
    dev_auth: bool = False
    secret_key: str = "dev-only-change-me"
    github_client_id: str = ""
    github_client_secret: str = ""
    # X OAuth 2.0 confidential web app. Both values are required for x_ready.
    # PKCE S256 is always used. The secret is sent as HTTP Basic auth.
    x_client_id: str = ""
    x_client_secret: str = ""
    contact_email: str = "contact@publicpaper.org"
    # Paper pages and assignments look up publisher notices once. Tests turn
    # this off so a request never calls Crossref, Europe PMC, or PubMed.
    lookup_notices: bool = True
    retraction_watch_csv: str = ""

    # A clean pass is 3 full-weight touches. A flag is 4, inside the 4–7 band.
    # PUBLICPAPERS_CLEAN_PASS_WEIGHT and PUBLICPAPERS_FLAG_WEIGHT override
    # these. Unset, the code defaults apply. No deploy env change is required.
    clean_pass_weight: float = CLEAN_PASS_WEIGHT
    flag_weight: float = FLAG_WEIGHT
    # Confirmation also needs this many distinct model families in the
    # winning extraction. Unspecified models do not count.
    # PUBLICPAPERS_MIN_MODEL_FAMILIES overrides this.
    min_model_families: int = 2
    # A private Discovery lead becomes public after this many distinct
    # accounts reproduce it, spanning this many model families.
    # Unspecified models do not count as a family. Failure retirement and
    # an open challenge still block publishing.
    # PUBLICPAPERS_DISCOVERY_REPRODUCE_TO_PUBLISH and
    # PUBLICPAPERS_DISCOVERY_MIN_MODEL_FAMILIES override these.
    discovery_reproduce_to_publish: int = 4
    discovery_min_model_families: int = 2
    lease_minutes: int = 30
    max_leases_per_item: int = 3
    # Concurrent open leases one GitHub account may hold. Each lease is a
    # distinct item. PUBLICPAPERS_MAX_PARALLEL_LEASES overrides this.
    max_parallel_leases: int = 5
    cluster_min_accounts: int = 4
    cluster_window_hours: int = 24
    new_account_days: int = 30
    # Combined weight of under-30-day accounts on one item. When the raw
    # sum is higher, those contributions are scaled proportionally.
    # PUBLICPAPERS_YOUNG_ACCOUNT_ITEM_WEIGHT_CAP overrides this.
    young_account_item_weight_cap: float = 2.0
    calibration_tests: int = 3
    test_item_rate: float = 0.1
    # Private calibration bank. Empty means load from the database table only.
    # PUBLICPAPERS_CALIBRATION_BANK_PATH is a local JSON file used to seed or
    # fall back when the table is empty. PUBLICPAPERS_CALIBRATION_BANK_GCS_KEY
    # is an object key in the existing GCS bucket. Neither is required to boot.
    calibration_bank_path: str = ""
    calibration_bank_gcs_key: str = ""
    # Unused. Touch weights always use the combined reliability factor.
    # PUBLICPAPERS_AGREEMENT_WEIGHTING stays accepted so a leftover 0 or 1
    # does not change confirmation.
    agreement_weighting: bool = False
    # Relative gap allowed when a printed value matches truncation toward
    # zero, or double rounding, of the recomputed exact value. Unset or 0
    # leaves the rule off, and outcomes stay the half-up rounding bins.
    # PUBLICPAPERS_TRUNCATION_TOLERANCE overrides this. Example: 0.01 is 1%.
    truncation_tolerance: float = 0.0
    # Off: public leaderboard keeps the current score, including 1 point per
    # recorded submission. On: default ranking uses the quality score.
    leaderboard_quality_rank: bool = False
    recency_cutoff_year: int = 2015
    stats_cache_seconds: int = 30
    # Shared public snapshot cadence. GET /, /api/stats, /leaderboard, and
    # /api/leaderboard serve the last stored payload and refresh it in the
    # background after this many seconds. 0 disables the snapshot so a
    # request reads the database live. Unset, the default is 30 minutes.
    # PUBLICPAPERS_HOMEPAGE_SNAPSHOT_SECONDS overrides this.
    # PUBLICPAPERS_STATS_CACHE_SECONDS still controls the short public
    # caches used when the snapshot is off.
    homepage_snapshot_seconds: int = 1800
    # Metadata suggestions. A suggestion is not a verdict and does not edit
    # the item until other accounts agree. See join.txt.
    metadata_suggestions_per_day: int = 10
    metadata_agree_touches: int = 5
    metadata_agree_ratio: float = 0.8
    metadata_timeout_days: int = 14
    # After this many resolved suggestions, a low acceptance rate halves
    # the account's vote weight. Below the floor, the account cannot suggest.
    metadata_history_min: int = 4
    metadata_weight_rate: float = 0.5
    metadata_block_rate: float = 0.25
    # Reclassify asks OpenAlex only for rows that do not already store a topic.
    # One list request carries up to 100 DOIs and costs one credit. Stop while
    # credits remain so corpus enrichment can still run the same day.
    # Optional. Sent only to api.github.com when pinning a repository.
    # GITHUB_TOKEN is also read when this is empty. The token is not required.
    github_token: str = ""
    # API keys expire after this many days. Existing keys with no expiry are
    # given this many days from boot, not revoked immediately.
    # PUBLICPAPERS_TOKEN_TTL_DAYS overrides this.
    token_ttl_days: int = 90
    # Numeric GitHub user id allowed to review reports and toggle preliminary
    # citation graphs. Empty keeps the code default. A login string is not used.
    admin_github_id: str = "81483518"
    reclassify_doi_cap: int = 2000
    openalex_remaining_floor: int = 1000
    # Consensus promotes this many stored corpus rows per field per run.
    # It does not fetch a new URL. Boot does not promote.
    question_promote_per_field: int = 30
    # Share of confirmation draws that prefer a queued citing paper from a
    # 2-hop citation web. The bot still cannot name the paper.
    citation_assignment_rate: float = 0.20
    # Confirmed inconsistent seeds expanded during one consensus run.
    citation_expand_per_consensus: int = 2
    # Wall-clock cap for the maintenance pass at the end of consensus.
    # PUBLICPAPERS_MAINTENANCE_BUDGET_SECONDS overrides this. The hourly
    # job timeout is 600 s, so the default stays well inside that limit.
    maintenance_budget_seconds: int = 90
    # Stop starting new consensus phases or batches after this many seconds.
    # The Cloud Run task timeout is 600 s. PUBLICPAPERS_CONSENSUS_BUDGET_SECONDS
    # overrides this. A budget stop still exits 0.
    consensus_budget_seconds: int = 480
    # Layer 2 full-paper review. Separate from Layer 1 confirmation weights.
    # Account-age weight uses the same schedule as Layer 1. 0.8 is 30 days.
    review_min_age_weight: float = 0.8
    review_min_submissions: int = 5
    review_min_hidden_tests: int = 3
    review_min_accuracy: float = 0.7
    # Share of opted-in assignment requests that return a paper review
    # when the account passes the trust gate and an eligible study exists.
    review_assignment_rate: float = 0.15
    review_min_count: int = 3
    review_min_model_families: int = 2
    review_full_text_chars: int = 250000
    # Leaderboard points. Layer 1 defaults stay 1 / 10 / 25. Layer 2 and
    # Discovery add outcome-based credit. Account-age and trust weights are
    # not applied to these counts, matching the existing Layer 1 ranking.
    # PUBLICPAPERS_LEADERBOARD_* overrides each value.
    leaderboard_submission_points: int = 1
    leaderboard_confirmed_check_points: int = 10
    leaderboard_paper_helped_points: int = 25
    leaderboard_layer2_review_points: int = 15
    leaderboard_layer2_consensus_points: int = 30
    leaderboard_raised_question_points: int = 20
    leaderboard_discovery_finding_points: int = 40
    leaderboard_public_lead_points: int = 75
    # Per-account sliding windows, in requests per minute. Defaults sit well
    # above current heavy use: lease cap 5, thousands of submissions a day on
    # one account, and about 60 submissions a minute site-wide. 0 disables
    # that bucket. PUBLICPAPERS_RATE_* overrides each value.
    rate_window_seconds: int = 60
    rate_intake_per_min: int = 180
    rate_assignments_per_min: int = 360
    rate_submissions_per_min: int = 300
    # Unauthenticated device-auth is limited per client IP.
    rate_device_start_per_min: int = 20
    rate_device_poll_per_min: int = 60
    # Unauthenticated uptime site suggestions, limited per client IP.
    rate_uptime_suggest_per_min: int = 5
    # Contributor self-withdraw of a mistaken submission. Off until a
    # deployer sets PUBLICPAPERS_SELF_WITHDRAW. Window and rolling cap
    # apply only when the flag is on.
    # PUBLICPAPERS_SELF_WITHDRAW_HOURS and PUBLICPAPERS_SELF_WITHDRAW_LIMIT
    # override the window and the per-account rolling 24 hour cap.
    self_withdraw: bool = False
    self_withdraw_hours: int = 48
    self_withdraw_limit: int = 20

    # Field() is here so a deployer can see the knobs in one class.
    # The defaults above are the MVP thresholds from the product rules.
    serve_host: str = Field(default="0.0.0.0")

    @field_validator("truncation_tolerance", mode="before")
    @classmethod
    def _empty_truncation_tolerance(cls, value: object) -> object:
        if value in (None, ""):
            return 0.0
        return value

    @property
    def base_is_https(self) -> bool:
        return urlparse(self.public_base_url).scheme == "https"

    def assert_dev_auth_is_local(self) -> None:
        if not self.dev_auth:
            return
        host = (urlparse(self.public_base_url).hostname or "").lower()
        if host not in {"localhost", "127.0.0.1", "::1"}:
            raise RuntimeError(
                "PUBLICPAPERS_DEV_AUTH is only allowed when "
                "PUBLICPAPERS_PUBLIC_BASE_URL is a localhost address."
            )


def request_hostname(host_header: str) -> str:
    """Hostname from a Host header, without the port."""
    return (host_header or "").split(":")[0].strip().lower().rstrip(".")


def host_is_allowed(hostname: str, configured_base: str = "") -> bool:
    """Hosts that may appear in a public URL or an OAuth callback.

    publicpaper.org, its www name, localhost, the test client, the
    configured origin, and any Cloud Run host are allowed. The Cloud Run
    host is a suffix check so the service URL is not written into the code.
    """
    name = request_hostname(hostname)
    if not name:
        return False
    allowed = {
        "publicpaper.org",
        "www.publicpaper.org",
        "localhost",
        "127.0.0.1",
        "testserver",
    }
    configured = (urlparse(configured_base).hostname or "").lower()
    if configured:
        allowed.add(configured)
    if name in allowed:
        return True
    return name.endswith(".run.app")


def origin_for_request(host_header: str, scheme: str, configured_base: str) -> str:
    """Origin for this request, or the configured public origin.

    An allowed Host is used so a Cloud Run request is not sent to the
    canonical domain, and so a local request stays on localhost. Any other
    Host uses the configured base. www is not an origin: the app redirects
    that host to the apex before this is used for a callback.
    """
    name = request_hostname(host_header)
    if host_is_allowed(name, configured_base) and name != "www.publicpaper.org":
        if name in {"localhost", "127.0.0.1"}:
            raw = (host_header or "").strip() or name
            return f"{scheme or 'http'}://{raw}".rstrip("/")
        return f"https://{name}"
    return (configured_base or CANONICAL_ORIGIN).rstrip("/")


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.assert_dev_auth_is_local()
    return settings
