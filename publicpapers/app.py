"""HTTP API and the small public site."""

from __future__ import annotations

import logging
import secrets
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlparse

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware
from pydantic import BaseModel, ConfigDict
from sqlalchemy.orm import Session

from publicpapers.config import CANONICAL_ORIGIN, Settings, origin_for_request, request_hostname
from publicpapers.db import (
    WEB_IDLE_IN_TRANSACTION,
    apply_request_timeouts,
    init_db,
    is_db_timeout,
    make_engine,
    make_session_factory,
)
from publicpapers.fields import FIELD_LABELS, FIELDS
from publicpapers.homepage import (
    homepage_data,
    snapshot_leaderboard,
    snapshot_stats,
    wait_for_homepage_refresh,
    warm_homepage_snapshot,
)
from publicpapers.device_auth import poll_device_flow, start_device_flow
from publicpapers.discovery import FAIL_TO_RETIRE, REPRODUCE_TO_PUBLISH
from publicpapers.jointext import agent_prompt, display_number, render_join_text
from publicpapers.labels import LABEL_DETAIL, is_citation_note, is_flag, is_substantive_flag, label_text
from publicpapers.httplog import (
    error_code_from_response,
    latency_ms,
    log_application_error,
    mark_request_start,
    should_log_response,
)
from publicpapers.logsetup import configure_logging
from publicpapers.models import Paper
from publicpapers.resolver import CrossrefResolver, load_retraction_dois
from publicpapers.service import (
    ApiError,
    accept_submission,
    assignment_payload,
    item_lookup,
    assign_item,
    lease_paper_context,
    contributor_confirmed_papers,
    contributor_own_submissions,
    contributor_from_bearer,
    contributor_public,
    link_github_identity,
    link_x_identity,
    unlink_identity,
    upsert_x_contributor,
    list_open_leases,
    list_api_tokens,
    revoke_api_token,
    revoke_api_tokens,
    rotate_api_token,
    ensure_hidden_tests,
    ingest_identifier,
    FINDING_KINDS,
    FINDINGS_ITEM_PAGE_SIZE,
    FINDINGS_PAPER_PAGE_SIZE,
    findings_category_choices,
    OWN_SUBMISSION_KINDS,
    OWN_SUBMISSION_VERDICT_OPTIONS,
    own_submission_share_text,
    leaderboard_rows,
    submission_for_contributor,
    submission_outcome,
    withdraw_own_submission,
    list_confirmed_papers,
    parse_leaderboard_window,
    public_paper,
    paper_page,
    pie_wedges,
    public_stats,
    recent_finding_papers,
    recent_findings,
    release_lease,
    amend_own_submission_label,
    preferences_public,
    release_stale_open_lease,
    flush_deferred_storage,
    set_preferences,
    upsert_github_contributor,
)
from publicpapers.merge import (
    cancel_pending_merge,
    consume_pending_merge,
    contributor_activity,
    contributor_is_empty,
    create_pending_merge,
    find_identity_owner,
    merge_contributors,
    merge_preview,
    transfer_empty_identity,
)
from publicpapers.storage import build_storage
from publicpapers.topics import resolve_topic_name

_SITE = Path(__file__).resolve().parent / "site"


def _signed_in_context(request: Request) -> dict:
    """Show account links when this browser already holds a session cookie."""
    header = request.headers.get("authorization", "")
    cookie = (request.cookies.get("pp_token") or "").strip()
    signed_in = bool(cookie) or header.lower().startswith("bearer ")
    return {"signed_in": signed_in}


templates = Jinja2Templates(
    directory=str(_SITE / "templates"),
    context_processors=[_signed_in_context],
)
logger = logging.getLogger("publicpapers")


def human_date(value: str | None) -> str:
    """Format an ISO timestamp as 'Sep 26, 2014' for HTML pages."""
    if not value:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    return f"{parsed.strftime('%b')} {parsed.day}, {parsed.year}"


templates.env.filters["human_date"] = human_date


class PreferencesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fields: list[str] | None = None
    recency: str | None = None
    kinds: list[str] | None = None


class AssignmentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SubmissionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=())
    lease_id: str
    model: str
    quote: str
    extraction: dict | None = None
    extractions: list[dict] | None = None
    label: str
    # Validated in the service so a wrong shape is bad_benign_explanations,
    # not a generic request error. Omitted fields stay None.
    benign_explanations_checked: object | None = None
    disproval_note: object | None = None


class IntakeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pmcid: str | None = None
    doi: str | None = None
    url: str | None = None


class DevicePollIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_code: str


class LabelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str


class WithdrawIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str


class ReleaseIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = None


class MetadataSuggestionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str
    proposed_value: str | None = None
    reason: str
    evidence: str


class MetadataVoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lease_id: str
    vote: str


class ReportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str
    message: str
    paper_id: str | None = None
    item_id: str | None = None
    url: str | None = None


class ReportStatusIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str


class UptimeSuggestionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    name: str | None = None
    note: str | None = None
    company: str | None = None


class ClusterReviewIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reviewed_abuse: bool


class CitationExpandIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    paper_id: str | None = None
    pmcid: str | None = None
    doi: str | None = None
    hops: int = 2
    queue: bool = True
    showcase: bool = False
    preliminary: bool = False


def _validation_message(path: str) -> str:
    """Each route names its own shape. The papers hint stays on /api/papers."""
    if path == "/api/papers" or path.startswith("/api/papers/"):
        return (
            "page and limit must be integers. Omit doi to list confirmed papers, "
            "or pass a DOI such as 10.1000/example."
        )
    if path.endswith("/label"):
        return "Send JSON with label. The original label is kept. The server outcome does not change."
    if "/api/submissions/" in path and path.endswith("/withdraw"):
        return "Send JSON with reason. reason needs at least 10 characters."
    if path == "/api/submissions":
        return (
            "A submission needs JSON with lease_id, model, quote, label, and extraction. "
            "extractions may be a list of rows for the same check. "
            "benign_explanations_checked and disproval_note are optional. "
            "See join.txt for the extraction shapes. year may be an integer or a digit string."
        )
    if path == "/api/me/preferences":
        return (
            "Send fields, recency, or kinds. Omitted keys keep their current values. "
            "null is not allowed. [] on fields or kinds accepts every value. "
            "Names are case-insensitive. any is sent on its own. "
            "recency is older, newer, or any."
        )
    if path == "/api/intake":
        return "Send JSON with pmcid, doi, or url as strings. Do not upload a file."
    if path == "/api/auth/device/token":
        return "Send JSON with device_code from POST /api/auth/device."
    if path == "/api/assignments":
        return (
            "An assignment body, when you send one, must be an empty JSON object. "
            "Optional query values are topic, citation_tier, and include_reviews."
        )
    if path == "/api/reviews":
        return (
            "A full-paper review needs JSON with paper_id, model, study_design, "
            "claims_match_results, evidence_strength, the four availability booleans, "
            "sample_size_summary, core_claims, key_limitations, open_questions, and key_concepts. "
            "See join.txt for the Layer 2 schema."
        )
    if path.endswith("/release"):
        return "Send JSON with an optional reason of skip or cannot_process."
    if path.endswith("/metadata-suggestions"):
        return (
            "Send kind, reason, and evidence. "
            "reason and evidence need at least 20 non-whitespace characters. "
            "proposed_value is required for wrong_field, wrong_kind, and duplicate."
        )
    if path.endswith("/withdraw") or "/metadata-suggestions/" in path:
        return "Withdraw is DELETE, or POST with no body, for your own open suggestion."
    if path == "/api/metadata-votes":
        return "Send lease_id and vote. vote is agree, disagree, or unsure."
    if path == "/api/reports":
        return (
            "Send kind and message. kind is wrong_field, wrong_metadata, "
            "broken_page, bad_task, bug, or other. "
            "message needs at least 10 characters after trimming, and at most 2000. "
            "paper_id, item_id, and url are optional strings."
        )
    if path.startswith("/api/admin/reports/"):
        return "Send JSON with status. status is resolved or dismissed."
    if path == "/api/admin/citations/expand":
        return (
            "Send paper_id, pmcid, or doi. hops is 1 or 2. "
            "queue, showcase, and preliminary are optional booleans."
        )
    return "The request was not understood. Send the JSON shape described in join.txt."


# This project's Cloud Run service. Other *.run.app hosts are not CORS origins.
CLOUD_RUN_ORIGIN = "https://publicpapers-606421678425.us-east1.run.app"


def cors_allow_origins(canonical: str) -> list[str]:
    """Credentialed CORS origins for this project.

    Third-party Cloud Run hosts are excluded. Localhost is included only when
    the configured public origin is itself a local development address.
    """
    origins: list[str] = []
    for origin in (
        CANONICAL_ORIGIN,
        "https://www.publicpaper.org",
        CLOUD_RUN_ORIGIN,
        canonical,
    ):
        cleaned = (origin or "").rstrip("/")
        if cleaned and cleaned not in origins:
            origins.append(cleaned)
    parsed = urlparse(canonical)
    host = (parsed.hostname or "").lower()
    if host in {"localhost", "127.0.0.1"}:
        scheme = parsed.scheme or "http"
        port = f":{parsed.port}" if parsed.port else ""
        for local_host in ("localhost", "127.0.0.1"):
            extra = f"{scheme}://{local_host}{port}"
            if extra not in origins:
                origins.append(extra)
    return origins


def _set_homepage_cache_headers(response: Response, snapshot_seconds: int) -> None:
    """Session-aware HTML includes sign-in links, so shared caches must not reuse it.

    The data snapshot is public. The rendered page is not: ``signed_in`` comes
    from the session cookie or Authorization header.
    """
    response.headers["Vary"] = "Cookie, Authorization"
    if snapshot_seconds > 0:
        browser_age = min(60, snapshot_seconds)
        stale = max(0, snapshot_seconds - browser_age)
        response.headers["Cache-Control"] = (
            f"private, max-age={browser_age}, stale-while-revalidate={stale}"
        )
        return
    response.headers["Cache-Control"] = "private, no-cache"


def _public_json_cache_headers(snapshot_seconds: int, stats_cache_seconds: int) -> dict[str, str]:
    """Public JSON may be reused by shared caches. Snapshot cadence wins when it is on."""
    if snapshot_seconds > 0:
        browser_age = min(60, snapshot_seconds)
        stale = max(0, snapshot_seconds - browser_age)
        return {
            "Cache-Control": (
                f"public, max-age={browser_age}, stale-while-revalidate={stale}"
            )
        }
    if stats_cache_seconds > 0:
        return {
            "Cache-Control": (
                f"public, max-age={stats_cache_seconds}, "
                f"stale-while-revalidate={stats_cache_seconds}"
            )
        }
    return {"Cache-Control": "no-store"}


def create_app(settings: Settings) -> FastAPI:
    configure_logging()
    settings.assert_dev_auth_is_local()
    from publicpapers.checks.truncation import bind_truncation_tolerance

    bind_truncation_tolerance(settings.truncation_tolerance)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        engine = make_engine(settings.database_url)
        init_db(engine, corpus_indexes=False)
        app.state.engine = engine
        app.state.Session = make_session_factory(engine)
        app.state.storage = build_storage(settings.storage_backend, settings.storage_dir, settings.gcs_bucket)
        app.state.http = httpx.Client(timeout=20.0)
        app.state.resolver = CrossrefResolver(
            settings.contact_email,
            load_retraction_dois(settings.retraction_watch_csv),
            client=app.state.http,
        )
        from publicpapers.reference_check import SessionReferenceCheckCache

        app.state.resolver.check_cache = SessionReferenceCheckCache(app.state.Session)
        with app.state.Session() as session:
            try:
                apply_request_timeouts(
                    session,
                    lock="5s",
                    statement="15s",
                    idle=WEB_IDLE_IN_TRANSACTION,
                )
                ensure_hidden_tests(session, app.state.storage, settings)
                from publicpapers.service import retire_burned_public_hidden_tests

                retire_burned_public_hidden_tests(session)
                session.commit()
            except Exception as exc:
                session.rollback()
                if is_db_timeout(exc):
                    logger.warning("ensure_hidden_tests skipped: %s", type(exc).__name__)
                else:
                    raise
        # Full-table submission re-grounding runs from
        # `python -m publicpapers submissions recheck`. Credit backfill,
        # open-question cleanup, and code-link cleanup run from
        # `python -m publicpapers maintenance run`. Confirmation demotion
        # runs in the consensus job, in batches, so a lock on items or
        # papers cannot hold this process before /health.
        warm_homepage_snapshot(app.state.Session, settings.homepage_snapshot_seconds)
        yield
        wait_for_homepage_refresh(timeout=10)
        app.state.http.close()
        engine.dispose()

    app = FastAPI(
        title="Public Paper",
        description="Public Paper. Advancing research, together.",
        lifespan=lifespan,
    )
    app.state.settings = settings
    canonical = settings.public_base_url.rstrip("/") or CANONICAL_ORIGIN
    templates.env.globals["canonical_origin"] = canonical
    templates.env.globals["site_name"] = "Public Paper"
    templates.env.globals["contact_email"] = settings.contact_email
    allowed = ["publicpaper.org", "www.publicpaper.org", "*.run.app", "localhost", "127.0.0.1", "testserver"]
    configured_host = request_hostname(canonical.split("://", 1)[-1])
    if configured_host and configured_host not in allowed and not configured_host.endswith(".run.app"):
        allowed.append(configured_host)
    # Outer middleware is added last. www is redirected before the host check.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_allow_origins(canonical),
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
    )

    @app.middleware("http")
    async def redirect_www(request: Request, call_next):
        host = request_hostname(request.headers.get("host", ""))
        if host == "www.publicpaper.org":
            target = CANONICAL_ORIGIN + request.url.path
            if request.url.query:
                target += "?" + request.url.query
            return RedirectResponse(target, status_code=301)
        # The Cloud Run host is not a public origin. 308 keeps the method and body.
        if host.endswith(".run.app") and request.url.path != "/health":
            target = CANONICAL_ORIGIN + request.url.path
            if request.url.query:
                target += "?" + request.url.query
            return RedirectResponse(target, status_code=308)
        return await call_next(request)

    @app.middleware("http")
    async def private_account_headers(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path == "/my-submissions" or path == "/api/me/submissions":
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        return response

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        from publicpapers.security_headers import apply_security_headers

        response = await call_next(request)
        apply_security_headers(response.headers)
        return response

    @app.middleware("http")
    async def log_application_errors(request: Request, call_next):
        mark_request_start(request)
        try:
            response = await call_next(request)
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                raise
            log_application_error(
                request,
                status=500,
                code=getattr(request.state, "error_code", None) or "internal_error",
                latency_ms=latency_ms(request),
            )
            raise
        code = error_code_from_response(request, response)
        if should_log_response(response.status_code, code):
            log_application_error(
                request,
                status=response.status_code,
                code=code,
                latency_ms=latency_ms(request),
            )
        request_id = getattr(request.state, "request_id", None)
        if request_id and "X-Request-Id" not in response.headers:
            response.headers["X-Request-Id"] = str(request_id)
        return response

    app.mount("/static", StaticFiles(directory=str(_SITE / "static")), name="static")

    def _refresh_paper_notices(session, doi: str) -> None:
        if not settings.lookup_notices or not doi or not doi.strip():
            return
        from publicpapers.checks.references import norm_doi
        from publicpapers.models import Paper
        from publicpapers.notices import ensure_paper_notices
        from sqlalchemy import select

        paper = session.scalar(select(Paper).where(Paper.doi == norm_doi(doi)))
        if paper is not None:
            ensure_paper_notices(session, paper, app.state.http)

    def db_session():
        session: Session = app.state.Session()
        session.info["defer_storage"] = []
        # Request path must not wait on the ledger seq advisory lock. Consensus
        # credits in short try-lock transactions; a missed credit is backfilled.
        session.info["ledger_lock"] = "none"
        try:
            apply_request_timeouts(session, idle=WEB_IDLE_IN_TRANSACTION)
            yield session
            session.commit()
            flush_deferred_storage(session)
        except Exception as exc:
            session.rollback()
            if is_db_timeout(exc):
                raise ApiError(
                    503,
                    "unavailable",
                    "The database is busy. Retry shortly.",
                ) from exc
            raise
        finally:
            session.close()

    def presented_token(request: Request) -> str:
        """The bearer or cookie token. A missing token is 401 before any session.

        FastAPI resolves this dependency before ``db_session``. An unauthenticated
        ``/api/me`` therefore does not open a database connection. A cold start
        still waits for process boot; this only skips the session on a warm instance.
        """
        header = request.headers.get("authorization", "")
        token = ""
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
        elif request.cookies.get("pp_token"):
            token = request.cookies.get("pp_token", "")
        if not token:
            base = settings.public_base_url.rstrip("/")
            raise ApiError(
                401,
                "token_missing",
                "No API token was sent. "
                f"A command-line agent can POST {base}/api/auth/device, "
                f"or ask a human to open {base}/auth/github or {base}/auth/x and paste the token back. "
                "Send it as Authorization: Bearer <token>.",
            )
        return token

    def require_contributor(
        request: Request,
        token: str = Depends(presented_token),
        session: Session = Depends(db_session),
    ):
        contributor = contributor_from_bearer(
            session,
            settings,
            token,
            dev_created_at=request.headers.get("x-dev-github-created-at"),
            dev_github_id=request.headers.get("x-dev-github-id"),
        )
        request.state.contributor_id = contributor.id
        return contributor

    def require_admin(contributor=Depends(require_contributor)):
        from publicpapers.reports import is_admin

        if not is_admin(contributor, settings):
            raise ApiError(403, "admin_required", "This account cannot review reports.")
        return contributor

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError):
        request.state.error_code = exc.code
        body = {"error": exc.code, "message": exc.message}
        body.update(getattr(exc, "extra", None) or {})
        headers = None
        if exc.status == 503:
            headers = {"Retry-After": "2"}
        elif exc.status == 429 and exc.code == "rate_limited":
            retry_after = (exc.extra or {}).get("retry_after") or 60
            headers = {"Retry-After": str(int(retry_after))}
        return JSONResponse(body, status_code=exc.status, headers=headers)

    def _timeout_response():
        return JSONResponse(
            {
                "error": "unavailable",
                "message": "The database is busy. Retry shortly.",
            },
            status_code=503,
            headers={"Retry-After": "2"},
        )

    @app.exception_handler(Exception)
    async def unhandled_error(request: Request, exc: Exception):
        if is_db_timeout(exc):
            request.state.error_code = "unavailable"
            logger.warning("db_timeout path=%s error=%s", request.url.path, type(exc).__name__)
            return _timeout_response()
        trace_id = getattr(request.state, "request_id", None) or uuid.uuid4().hex
        request.state.error_code = "internal_error"
        logger.exception("internal_error trace_id=%s path=%s", trace_id, request.url.path)
        return JSONResponse({"error": "internal_error", "trace_id": trace_id}, status_code=500)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        if request.url.path.endswith("/label"):
            unknown = [
                str(err.get("loc", ("",))[-1])
                for err in exc.errors()
                if err.get("type") == "extra_forbidden" and err.get("loc")
            ]
            if unknown:
                names = ", ".join(unknown)
                return JSONResponse(
                    {
                        "error": "bad_request",
                        "message": f"Unknown key: {names}. Send JSON with label.",
                    },
                    status_code=422,
                )
        return JSONResponse(
            {"error": "bad_request", "message": _validation_message(request.url.path)},
            status_code=422,
        )

    @app.get("/health")
    def health():
        return {"status": "ok"}

    def _oauth_callback(request: Request) -> str:
        origin = origin_for_request(
            request.headers.get("host", ""),
            request.url.scheme,
            settings.public_base_url,
        )
        return origin.rstrip("/") + "/auth/github/callback"

    def _x_oauth_callback(request: Request) -> str:
        origin = origin_for_request(
            request.headers.get("host", ""),
            request.url.scheme,
            settings.public_base_url,
        )
        return origin.rstrip("/") + "/auth/x/callback"

    def _github_ready() -> bool:
        return bool(settings.github_client_id and settings.github_client_secret)

    def _x_ready() -> bool:
        return bool(settings.x_client_id and settings.x_client_secret)

    def _set_oauth_cookie(response, name: str, value: str, redirect: str) -> None:
        response.set_cookie(
            name,
            value,
            httponly=True,
            max_age=600,
            samesite="lax",
            secure=redirect.startswith("https://"),
        )

    @app.get("/favicon.ico")
    def favicon():
        return RedirectResponse("/static/favicon.svg", status_code=307)

    @app.get("/robots.txt", response_class=PlainTextResponse)
    def robots():
        base = settings.public_base_url.rstrip("/")
        return PlainTextResponse(
            "User-agent: *\n"
            "Allow: /\n"
            "Disallow: /my-submissions\n"
            f"Sitemap: {base}/sitemap.xml\n"
        )

    @app.get("/sitemap.xml")
    def sitemap():
        base = settings.public_base_url.rstrip("/")
        paths = [
            "/",
            "/how-it-works",
            "/about",
            "/new-research",
            "/lookup",
            "/findings",
            "/citations",
            "/leaderboard",
            "/terms",
            "/privacy",
            "/contact",
            "/corrections",
        ]
        # /uptime is public and unlisted. It stays off the sitemap.
        urls = "\n".join(f"  <url><loc>{base}{path}</loc></url>" for path in paths)
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"{urls}\n</urlset>\n"
        )
        return Response(body, media_type="application/xml")

    @app.get("/join.txt", response_class=PlainTextResponse)
    def join_txt():
        return PlainTextResponse(
            render_join_text(
                settings.public_base_url.rstrip("/"),
                clean_pass_weight=settings.clean_pass_weight,
                flag_weight=settings.flag_weight,
                min_model_families=settings.min_model_families,
                metadata_agree_touches=settings.metadata_agree_touches,
                metadata_agree_ratio=settings.metadata_agree_ratio,
                metadata_timeout_days=settings.metadata_timeout_days,
                contact_email=settings.contact_email,
                discovery_rate=settings.discovery_rate,
                frontier_random_share=settings.frontier_random_share,
                young_account_item_weight_cap=settings.young_account_item_weight_cap,
                cluster_min_accounts=settings.cluster_min_accounts,
                new_account_days=settings.new_account_days,
                self_withdraw=settings.self_withdraw,
                self_withdraw_hours=settings.self_withdraw_hours,
                self_withdraw_limit=settings.self_withdraw_limit,
            )
        )

    @app.get("/client.py", response_class=PlainTextResponse)
    def client_py():
        path = Path(__file__).resolve().parents[1] / "scripts" / "client.py"
        if not path.is_file():
            raise ApiError(404, "client_missing", "The client script is not on this server.")
        return PlainTextResponse(path.read_text(encoding="utf-8"), media_type="text/x-python")

    def _limit(session: Session, bucket: str, limit: int) -> None:
        from publicpapers.ratelimit import enforce_rate_limit

        enforce_rate_limit(
            session,
            bucket=bucket,
            limit=limit,
            window_seconds=settings.rate_window_seconds,
        )

    @app.post("/api/auth/device")
    def auth_device_start(request: Request, session: Session = Depends(db_session)):
        from publicpapers.ratelimit import client_ip

        _limit(session, f"device_start:{client_ip(request)}", settings.rate_device_start_per_min)
        return start_device_flow(app.state.http, settings)

    def _limit_device_poll(request: Request, session: Session = Depends(db_session)) -> None:
        from publicpapers.ratelimit import client_ip

        _limit(session, f"device_poll:{client_ip(request)}", settings.rate_device_poll_per_min)

    @app.post("/api/auth/device/token")
    def auth_device_poll(
        body: DevicePollIn,
        session: Session = Depends(db_session),
        _limited: None = Depends(_limit_device_poll),
    ):
        del _limited
        return poll_device_flow(app.state.http, session, settings, body.device_code)

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, session: Session = Depends(db_session)):
        snapshot_seconds = settings.homepage_snapshot_seconds
        if snapshot_seconds > 0:
            snapshot = homepage_data(
                session,
                cache_seconds=snapshot_seconds,
                session_factory=app.state.Session,
            )
            stats = snapshot["stats"]
            findings_papers = snapshot["findings"]
            leaders = snapshot["leaders"]
            finding_of_the_week = snapshot.get("finding_of_the_week")
            featured_cards = snapshot.get("featured_findings") or []
            inconsistency_headline = snapshot.get("inconsistency_headline") or {}
        else:
            from publicpapers.inconsistent import featured_findings

            stats = public_stats(session, cache_seconds=settings.stats_cache_seconds)
            findings = recent_finding_papers(session, limit=10)
            leaders = leaderboard_rows(
                session,
                limit=10,
                window="all",
                cache_seconds=settings.stats_cache_seconds,
                settings=settings,
            )
            findings_papers = findings["papers"]
            featured = featured_findings(session)
            finding_of_the_week = featured["finding_of_the_week"]
            featured_cards = featured["featured_findings"]
            inconsistency_headline = featured["inconsistency_headline"]
        base = settings.public_base_url.rstrip("/")
        response = templates.TemplateResponse(
            request,
            "home.html",
            {
                "stats": stats,
                "fields_indexed": pie_wedges(stats.get("fields_indexed") or []),
                "fields_queued": pie_wedges(stats.get("fields_queued") or []),
                "fields_in_progress": pie_wedges(stats.get("fields_in_progress") or []),
                "fields_confirmed": pie_wedges(stats.get("fields_confirmed") or []),
                "fields_opened": pie_wedges(stats.get("fields_opened") or []),
                "models": pie_wedges(stats.get("checks_by_model") or []),
                "findings": findings_papers,
                "leaders": leaders,
                "finding_of_the_week": finding_of_the_week,
                "featured_findings": featured_cards,
                "inconsistency_headline": inconsistency_headline,
                "fields": FIELDS,
                "field_labels": FIELD_LABELS,
                "agent_prompt": agent_prompt(base),
                "public_base_url": base,
                "dev_auth": settings.dev_auth,
                "github_ready": _github_ready(),
                "x_ready": _x_ready(),
            },
        )
        _set_homepage_cache_headers(response, snapshot_seconds)
        return response

    @app.get("/api/stats")
    def api_stats(session: Session = Depends(db_session)):
        snapshot_seconds = settings.homepage_snapshot_seconds
        if snapshot_seconds > 0:
            payload = snapshot_stats(
                session,
                cache_seconds=snapshot_seconds,
                session_factory=app.state.Session,
            )
        else:
            payload = public_stats(session, cache_seconds=settings.stats_cache_seconds)
        return JSONResponse(
            payload,
            headers=_public_json_cache_headers(snapshot_seconds, settings.stats_cache_seconds),
        )

    @app.get("/api/topics")
    def api_topics():
        from publicpapers.topics import topics_discovery_payload

        return topics_discovery_payload()

    @app.get("/api/discovery/status")
    def api_discovery_status(session: Session = Depends(db_session)):
        from publicpapers.discovery import discovery_status

        return discovery_status(session)

    @app.get("/api/findings/recent")
    def api_findings_recent(
        page: int = 1,
        limit: int = 10,
        status: str | None = None,
        kind: str | None = None,
        session: Session = Depends(db_session),
    ):
        if status == "":
            status = None
        if kind == "":
            kind = None
        # The unfiltered first page may reuse its payload. Other pages reuse
        # the matching count for the same short window, then read that page.
        return recent_findings(
            session,
            page=page,
            limit=limit,
            status=status,
            kind=kind,
            cache_seconds=settings.stats_cache_seconds,
        )

    def _explorer_payload(session: Session, request: Request) -> dict:
        from publicpapers.explorer.engine import explore, state_query

        params = dict(request.query_params)
        payload = explore(
            session,
            params,
            min_n=settings.explorer_min_n,
            cache_seconds=settings.explorer_cache_seconds,
            row_limit=settings.explorer_fallback_row_limit,
        )
        state = payload["state"]
        rates = [row["rate"] for row in payload["groups"] if row.get("rate") is not None]
        peak = max(rates) if rates else 0
        for row in payload["groups"]:
            if row.get("rate") is None or peak <= 0:
                row["bar_width"] = 0
            else:
                row["bar_width"] = max(2, round(100 * float(row["rate"]) / peak))
        drill_hrefs = {
            row["key"]: state_query(state, drill=row["key"], page=1) for row in payload["groups"]
        }
        page_n = payload["page"]
        page_count = payload["page_count"]
        payload.update(
            {
                "drill_hrefs": drill_hrefs,
                "fallback_limit": settings.explorer_fallback_row_limit,
                "prev_href": state_query(state, page=page_n - 1) if page_n > 1 else "",
                "next_href": state_query(state, page=page_n + 1) if page_n < page_count else "",
            }
        )
        return payload

    @app.get("/findings", response_class=HTMLResponse)
    def findings_page(request: Request, session: Session = Depends(db_session)):
        payload = _explorer_payload(session, request)
        return templates.TemplateResponse(request, "findings.html", payload)

    @app.get("/api/findings/explore")
    def api_findings_explore(request: Request, session: Session = Depends(db_session)):
        payload = _explorer_payload(session, request)
        payload.pop("drill_hrefs", None)
        return payload

    @app.get("/api/findings/suggest")
    def api_findings_suggest(q: str = "", session: Session = Depends(db_session)):
        from publicpapers.explorer.engine import suggest

        return {"suggestions": suggest(session, q)}

    @app.get("/findings/items", response_class=HTMLResponse)
    def findings_items_page(
        request: Request,
        page: int = 1,
        kind: str = "",
        category: str = "",
        view: str = "",
        sort: str = "",
        journal: str = "",
        year: str = "",
        q: str = "",
        session: Session = Depends(db_session),
    ):
        from publicpapers.inconsistent import findings_href, list_inconsistent_findings

        payload = list_inconsistent_findings(
            session,
            page=page,
            view=view or "cards",
            sort=sort or "impact",
            kind=kind,
            category=category,
            journal=journal,
            year=year,
            q=q,
        )
        href_args = {
            "view": payload["view"],
            "sort": payload["sort"],
            "kind": payload["kind"],
            "category": payload["category"],
            "journal": payload["journal"],
            "year": payload["year"],
            "q": payload["q"],
        }
        page_n = payload["page"]
        page_count = payload["page_count"]
        return templates.TemplateResponse(
            request,
            "findings_items.html",
            {
                **payload,
                "kinds": FINDING_KINDS,
                "categories": findings_category_choices(),
                "cards_href": findings_href(**{**href_args, "view": "cards"}),
                "list_href": findings_href(**{**href_args, "view": "list"}),
                "sort_hrefs": {
                    name: findings_href(**{**href_args, "view": "list", "sort": name})
                    for name in ("impact", "date", "citations", "discrepancy", "confirmations")
                },
                "prev_href": findings_href(**href_args, page=page_n - 1) if page_n > 1 else "",
                "next_href": findings_href(**href_args, page=page_n + 1) if page_n < page_count else "",
            },
        )

    @app.get("/findings/{item_id}/share.png")
    def finding_share_image(item_id: str, session: Session = Depends(db_session)):
        from publicpapers.inconsistent import load_finding
        from publicpapers.share_image import load_or_render

        card = load_finding(session, item_id)
        if card is None:
            return Response(status_code=404)
        png = load_or_render(app.state.storage, card["item_id"], card)
        return Response(
            content=png,
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.get("/findings/{item_id}", response_class=HTMLResponse)
    def finding_detail_page(item_id: str, request: Request, session: Session = Depends(db_session)):
        from publicpapers.inconsistent import load_finding

        card = load_finding(session, item_id)
        if card is None:
            return templates.TemplateResponse(
                request,
                "finding_detail.html",
                {
                    "card": {
                        "title": "Finding",
                        "before_after": "This finding is not public.",
                        "explanation": "",
                        "share_image": "/static/og-image.png",
                        "journal": None,
                        "year": None,
                        "math_steps": [],
                        "quote": "",
                        "source_href": "",
                        "doi": "",
                        "item_id": "",
                        "paper_id": "",
                        "permalink": "/findings",
                    },
                    "share_href": "/findings",
                    "missing": True,
                },
                status_code=404,
            )
        origin = (settings.public_base_url or "").rstrip("/")
        permalink = f"{origin}{card['permalink']}"
        share_href = "https://x.com/intent/post?" + urlencode(
            {"text": card["share_text"], "url": permalink}
        )
        return templates.TemplateResponse(
            request,
            "finding_detail.html",
            {"card": card, "share_href": share_href, "missing": False},
        )

    @app.get("/reports", response_class=HTMLResponse)
    def reports_page(
        request: Request,
        item_id: str = "",
        paper_id: str = "",
        session: Session = Depends(db_session),
    ):
        contributor = _session_contributor(request, session)
        origin = (settings.public_base_url or "").rstrip("/")
        page_url = origin + request.url.path
        if item_id:
            page_url = f"{origin}/findings/{item_id}"
        return templates.TemplateResponse(
            request,
            "reports.html",
            {
                "item_id": item_id[:36],
                "paper_id": paper_id[:36],
                "page_url": page_url,
                "signed_in": contributor is not None,
                "submitted": False,
                "error": "",
            },
        )

    @app.post("/reports", response_class=HTMLResponse)
    async def reports_submit(request: Request, session: Session = Depends(db_session)):
        from urllib.parse import parse_qs

        from publicpapers.reports import create_report

        contributor = _session_contributor(request, session)
        raw = (await request.body()).decode("utf-8", "replace")
        fields = {key: (values[0] if values else "") for key, values in parse_qs(raw, keep_blank_values=True).items()}
        item_id = (fields.get("item_id") or "")[:36]
        paper_id = (fields.get("paper_id") or "")[:36]
        page_url = fields.get("url") or ""
        error = ""
        submitted = False
        if contributor is None:
            error = "Sign in to send a report."
        else:
            try:
                create_report(
                    session,
                    contributor,
                    fields.get("kind") or "other",
                    fields.get("message") or "",
                    paper_id=paper_id or None,
                    item_id=item_id or None,
                    url=page_url or None,
                )
                submitted = True
            except ApiError as exc:
                error = exc.message
        return templates.TemplateResponse(
            request,
            "reports.html",
            {
                "item_id": item_id,
                "paper_id": paper_id,
                "page_url": page_url,
                "signed_in": contributor is not None,
                "submitted": submitted,
                "error": error,
            },
        )

    @app.get("/leaderboard", response_class=HTMLResponse)
    def leaderboard_page(
        request: Request,
        window: str = "all",
        view: str = "",
        session: Session = Depends(db_session),
    ):
        try:
            name, since = parse_leaderboard_window(window)
        except ApiError:
            name, since = "all", None
        rank_view = "quality" if (view or "").strip().lower() == "quality" or settings.leaderboard_quality_rank else "default"
        snapshot_seconds = settings.homepage_snapshot_seconds
        if rank_view == "default" and snapshot_seconds > 0:
            rows = snapshot_leaderboard(
                session,
                name,
                cache_seconds=snapshot_seconds,
                session_factory=app.state.Session,
            )
        else:
            rows = leaderboard_rows(
                session,
                since=since,
                window=name,
                cache_seconds=settings.stats_cache_seconds,
                settings=settings,
                view=rank_view,
            )
        response = templates.TemplateResponse(
            request,
            "leaderboard.html",
            {
                "rows": rows,
                "window": name,
                "rank_view": rank_view,
            },
        )
        _set_homepage_cache_headers(response, snapshot_seconds)
        return response

    def _site_page_context() -> dict:
        return {
            "contact_email": settings.contact_email,
            "effective_date": "December 30, 2026",
            "operator_name": "TWRAI LLC",
            "operator_address": "501 E Kennedy Blvd, Ste 650, Tampa, FL 33602",
            "github_issues": "https://github.com/bensilone/publicpaper/issues",
            "github_security": "https://github.com/bensilone/publicpaper/security/advisories/new",
            "clean_pass_weight": display_number(settings.clean_pass_weight),
            "flag_weight": display_number(settings.flag_weight),
            "min_model_families": display_number(settings.min_model_families),
        }

    def _uptime_page(request: Request, session: Session, *, thanks: bool = False, error: str = ""):
        from publicpapers.uptime.summary import load_summary

        summary = load_summary(session)
        response = templates.TemplateResponse(
            request,
            "uptime.html",
            {"summary": summary, "suggest_thanks": thanks, "suggest_error": error},
        )
        response.headers["Cache-Control"] = "private, max-age=30, stale-while-revalidate=30"
        response.headers["Vary"] = "Cookie, Authorization"
        return response

    def _limit_uptime_suggest(request: Request, session: Session) -> None:
        from publicpapers.ratelimit import client_ip

        _limit(session, f"uptime_suggest:{client_ip(request)}", settings.rate_uptime_suggest_per_min)

    @app.get("/uptime", response_class=HTMLResponse)
    def uptime_page(request: Request, session: Session = Depends(db_session)):
        thanks = request.query_params.get("thanks") == "1"
        return _uptime_page(request, session, thanks=thanks)

    @app.post("/uptime/suggest", response_class=HTMLResponse)
    async def uptime_suggest_form(request: Request, session: Session = Depends(db_session)):
        from publicpapers.ratelimit import client_ip
        from publicpapers.uptime.suggest import create_suggestion

        raw = (await request.body()).decode("utf-8", "replace")
        fields = {key: (values[0] if values else "") for key, values in parse_qs(raw, keep_blank_values=True).items()}
        try:
            _limit_uptime_suggest(request, session)
            create_suggestion(
                session,
                url=fields.get("url") or "",
                name=fields.get("name"),
                note=fields.get("note"),
                ip=client_ip(request),
                secret=settings.secret_key,
                honeypot=fields.get("company"),
            )
        except ApiError as exc:
            return _uptime_page(request, session, error=exc.message)
        return RedirectResponse("/uptime?thanks=1", status_code=303)

    @app.get("/api/uptime")
    def api_uptime(session: Session = Depends(db_session)):
        from publicpapers.uptime.summary import load_summary

        return JSONResponse(
            load_summary(session),
            headers={"Cache-Control": "public, max-age=30, stale-while-revalidate=30"},
        )

    @app.post("/api/uptime/suggestions")
    def api_uptime_suggestion(
        body: UptimeSuggestionIn,
        request: Request,
        session: Session = Depends(db_session),
    ):
        from publicpapers.ratelimit import client_ip
        from publicpapers.uptime.suggest import create_suggestion

        _limit_uptime_suggest(request, session)
        result = create_suggestion(
            session,
            url=body.url,
            name=body.name,
            note=body.note,
            ip=client_ip(request),
            secret=settings.secret_key,
            honeypot=body.company,
        )
        return {
            "ok": True,
            "message": "Thanks. A person will review this suggestion. It is not added to the monitored list automatically.",
            "stored": result["stored"],
        }

    @app.get("/api/admin/uptime/suggestions")
    def api_admin_uptime_suggestions(
        status: str | None = "pending",
        _admin=Depends(require_admin),
        session: Session = Depends(db_session),
    ):
        from publicpapers.uptime.suggest import list_suggestions

        wanted = None if status in {None, "", "all"} else status
        return {"suggestions": list_suggestions(session, status=wanted)}

    @app.get("/about", response_class=HTMLResponse)
    def about_page(request: Request):
        return templates.TemplateResponse(request, "about.html", _site_page_context())

    @app.get("/terms", response_class=HTMLResponse)
    def terms_page(request: Request):
        return templates.TemplateResponse(request, "terms.html", _site_page_context())

    @app.get("/privacy", response_class=HTMLResponse)
    def privacy_page(request: Request):
        return templates.TemplateResponse(request, "privacy.html", _site_page_context())

    @app.get("/contact", response_class=HTMLResponse)
    def contact_page(request: Request):
        return templates.TemplateResponse(request, "contact.html", _site_page_context())

    @app.get("/corrections", response_class=HTMLResponse)
    def corrections_page(request: Request):
        return templates.TemplateResponse(request, "corrections.html", _site_page_context())

    @app.get("/how-it-works", response_class=HTMLResponse)
    def how_it_works(request: Request):
        ratio = float(settings.metadata_agree_ratio)
        percent = display_number(ratio * 100)
        return templates.TemplateResponse(
            request,
            "how.html",
            {
                "clean_pass_weight": display_number(settings.clean_pass_weight),
                "flag_weight": display_number(settings.flag_weight),
                "min_model_families": display_number(settings.min_model_families),
                "metadata_agree_touches": display_number(settings.metadata_agree_touches),
                "metadata_agree_percent": percent,
                "metadata_timeout_days": display_number(settings.metadata_timeout_days),
                "reproduce_to_publish": REPRODUCE_TO_PUBLISH,
                "fail_to_retire": FAIL_TO_RETIRE,
                "min_filter_pool_size": display_number(settings.min_filter_pool_size),
                "max_parallel_leases": display_number(settings.max_parallel_leases),
                "review_min_submissions": display_number(settings.review_min_submissions),
                "review_min_accuracy": display_number(settings.review_min_accuracy),
                "review_min_count": display_number(settings.review_min_count),
                "review_min_model_families": display_number(settings.review_min_model_families),
                "review_full_text_chars": f"{int(settings.review_full_text_chars):,}",
            },
        )

    def _new_research_redirect(request: Request, path: str) -> RedirectResponse:
        target = path
        if request.url.query:
            target = f"{path}?{request.url.query}"
        return RedirectResponse(target, status_code=301)

    @app.get("/discoveries")
    def discoveries_redirect(request: Request):
        return _new_research_redirect(request, "/new-research")

    @app.get("/discoveries/{finding_id}")
    def discovery_redirect(finding_id: str, request: Request):
        return _new_research_redirect(request, f"/new-research/{finding_id}")

    @app.get("/new-research", response_class=HTMLResponse)
    def new_research_page(request: Request, session: Session = Depends(db_session)):
        from publicpapers.discovery import public_findings
        from publicpapers.reviews import published_research_leads

        return templates.TemplateResponse(
            request,
            "discoveries.html",
            {
                "findings": public_findings(session),
                "research_leads": published_research_leads(session, settings),
            },
        )

    @app.get("/api/discoveries")
    def api_discoveries(session: Session = Depends(db_session)):
        from publicpapers.discovery import public_findings
        from publicpapers.reviews import published_research_leads

        return {
            "findings": public_findings(session),
            "research_leads": published_research_leads(session, settings),
        }

    @app.get("/new-research/{finding_id}", response_class=HTMLResponse)
    def new_research_finding_page(finding_id: str, request: Request, session: Session = Depends(db_session)):
        from publicpapers.discovery import public_finding

        finding = public_finding(session, finding_id)
        if finding is None:
            return templates.TemplateResponse(
                request,
                "discovery.html",
                {"missing": True, "finding": None},
                status_code=404,
            )
        return templates.TemplateResponse(
            request,
            "discovery.html",
            {"missing": False, "finding": finding},
        )

    @app.get("/api/discoveries/{finding_id}")
    def api_discovery(finding_id: str, session: Session = Depends(db_session)):
        from publicpapers.discovery import public_finding

        finding = public_finding(session, finding_id)
        if finding is None:
            raise ApiError(404, "not_published", "This finding is no longer published.")
        return finding

    @app.get("/contributors/{name}", response_class=HTMLResponse)
    def contributor_page(name: str, request: Request, session: Session = Depends(db_session)):
        from publicpapers.models import Contributor
        from publicpapers.ledger import public_profile
        from sqlalchemy import select

        from publicpapers.identity import display_login, find_contributor_by_login

        person = find_contributor_by_login(session, name)
        if person is None:
            return templates.TemplateResponse(
                request,
                "contributor.html",
                {"missing": True, "login": name, "profile": None},
                status_code=404,
            )
        return templates.TemplateResponse(
            request,
            "contributor.html",
            {"missing": False, "login": display_login(person), "profile": public_profile(session, person.id)},
        )

    @app.get("/api/contributors/{name}")
    def api_contributor(name: str, session: Session = Depends(db_session)):
        from publicpapers.models import Contributor
        from publicpapers.ledger import public_profile
        from sqlalchemy import select

        from publicpapers.identity import display_login, find_contributor_by_login

        person = find_contributor_by_login(session, name)
        if person is None:
            raise ApiError(404, "not_found", "No contributor has that login.")
        body = public_profile(session, person.id)
        body["login"] = display_login(person)
        return body

    @app.get("/api/me/leads")
    def api_my_leads(contributor=Depends(require_contributor), session: Session = Depends(db_session)):
        from publicpapers.discovery import own_leads

        return {"leads": own_leads(session, contributor.id)}

    @app.get("/lookup", response_class=HTMLResponse)
    def lookup(request: Request, doi: str = "", pmcid: str = "", session: Session = Depends(db_session)):
        if doi.strip():
            _refresh_paper_notices(session, doi)
            try:
                result = paper_page(session, request.app.state.storage, doi, settings=settings)
            except ApiError as exc:
                return templates.TemplateResponse(
                    request,
                    "lookup.html",
                    {"result": {"status": "invalid", "error": exc.code, "doi": doi}},
                    status_code=exc.status,
                )
            response = templates.TemplateResponse(request, "paper.html", {"result": result})
            response.headers["Cache-Control"] = "private, no-store"
            return response
        if pmcid.strip():
            try:
                result = paper_page(session, request.app.state.storage, pmcid=pmcid, settings=settings)
            except ApiError as exc:
                return templates.TemplateResponse(
                    request,
                    "lookup.html",
                    {"result": {"status": "invalid", "error": exc.code, "pmcid": pmcid}},
                    status_code=exc.status,
                )
            if result.get("doi"):
                _refresh_paper_notices(session, str(result["doi"]))
                return RedirectResponse(
                    url=f"/lookup?doi={quote(str(result['doi']), safe='/')}",
                    status_code=302,
                )
            response = templates.TemplateResponse(request, "paper.html", {"result": result})
            response.headers["Cache-Control"] = "private, no-store"
            return response
        return templates.TemplateResponse(request, "lookup.html", {"result": None})

    def _viewer_is_admin(request: Request, session: Session) -> bool:
        from publicpapers.reports import is_admin

        contributor = _session_contributor(request, session)
        return bool(contributor is not None and is_admin(contributor, settings))

    def _citation_graph_payload(
        request: Request,
        session: Session,
        *,
        paper_id: str = "",
        pmcid: str = "",
        doi: str = "",
        preliminary: str = "",
    ):
        from publicpapers.citations import citation_graph, find_expansion, list_expansions, preliminary_allowed

        expansion = find_expansion(
            session,
            paper_id=paper_id or None,
            pmcid=pmcid or None,
            doi=doi or None,
        )
        requested = preliminary in {"1", "true", "yes"}
        include = preliminary_allowed(
            expansion,
            requested=requested,
            is_admin=_viewer_is_admin(request, session),
        )
        if expansion is None:
            return {
                "seed": None,
                "nodes": [],
                "edges": [],
                "summary": None,
                "propagation": {"chains": [], "edge_ids": [], "node_ids": [], "compounding_count": 0},
                "expansion": None,
                "include_preliminary": False,
                "preliminary_available": False,
                "banner": None,
                "recent": list_expansions(session),
                "missing": True,
            }
        payload = citation_graph(session, expansion, include_preliminary=include)
        payload["recent"] = list_expansions(session)
        payload["missing"] = False
        payload["preliminary_toggle"] = bool(expansion.showcase) or _viewer_is_admin(request, session)
        return payload

    @app.get("/citations", response_class=HTMLResponse)
    def citations_index(
        request: Request,
        doi: str = "",
        pmcid: str = "",
        paper_id: str = "",
        preliminary: str = "",
        session: Session = Depends(db_session),
    ):
        if not preliminary:
            from publicpapers.citations import find_expansion

            expansion = find_expansion(
                session,
                paper_id=paper_id or None,
                pmcid=pmcid or None,
                doi=doi or None,
            )
            if expansion is not None and expansion.showcase:
                preliminary = "1"
        payload = _citation_graph_payload(
            request,
            session,
            paper_id=paper_id,
            pmcid=pmcid,
            doi=doi,
            preliminary=preliminary,
        )
        return templates.TemplateResponse(
            request,
            "citations.html",
            {
                "graph": payload,
                "doi": doi,
                "pmcid": pmcid,
                "paper_id": paper_id,
            },
        )

    @app.get("/citations/{pmcid}", response_class=HTMLResponse)
    def citations_pmcid(
        request: Request,
        pmcid: str,
        preliminary: str = "",
        session: Session = Depends(db_session),
    ):
        if not preliminary:
            from publicpapers.citations import find_expansion

            expansion = find_expansion(session, pmcid=pmcid)
            if expansion is not None and expansion.showcase:
                preliminary = "1"
        payload = _citation_graph_payload(
            request, session, pmcid=pmcid, preliminary=preliminary
        )
        return templates.TemplateResponse(
            request,
            "citations.html",
            {"graph": payload, "doi": "", "pmcid": pmcid, "paper_id": ""},
        )

    @app.get("/papers/{paper_id}/citations", response_class=HTMLResponse)
    def citations_paper(
        request: Request,
        paper_id: str,
        preliminary: str = "",
        session: Session = Depends(db_session),
    ):
        if not preliminary:
            from publicpapers.citations import find_expansion

            expansion = find_expansion(session, paper_id=paper_id)
            if expansion is not None and expansion.showcase:
                preliminary = "1"
        payload = _citation_graph_payload(
            request, session, paper_id=paper_id, preliminary=preliminary
        )
        return templates.TemplateResponse(
            request,
            "citations.html",
            {"graph": payload, "doi": "", "pmcid": "", "paper_id": paper_id},
        )

    @app.get("/api/citations")
    def api_citations(
        request: Request,
        doi: str = "",
        pmcid: str = "",
        paper_id: str = "",
        preliminary: str = "",
        session: Session = Depends(db_session),
    ):
        if not (doi or pmcid or paper_id):
            from publicpapers.citations import list_expansions

            return {"expansions": list_expansions(session)}
        payload = _citation_graph_payload(
            request,
            session,
            paper_id=paper_id,
            pmcid=pmcid,
            doi=doi,
            preliminary=preliminary,
        )
        if payload.get("missing"):
            raise ApiError(404, "citation_web_missing", "That citation web has not been expanded yet.")
        return payload

    @app.get("/api/papers/{paper_id}/citations")
    def api_paper_citations(
        paper_id: str,
        request: Request,
        preliminary: str = "",
        session: Session = Depends(db_session),
    ):
        payload = _citation_graph_payload(
            request, session, paper_id=paper_id, preliminary=preliminary
        )
        if payload.get("missing"):
            raise ApiError(404, "citation_web_missing", "That citation web has not been expanded yet.")
        return payload

    @app.post("/api/admin/citations/expand")
    def api_admin_citation_expand(
        body: CitationExpandIn,
        _admin=Depends(require_admin),
        session: Session = Depends(db_session),
    ):
        from publicpapers.citations import expand_citation_web
        from publicpapers.corpus.http import PoliteClient, RateLimited
        from publicpapers.intake.fetch import UpstreamError

        if not (body.paper_id or body.pmcid or body.doi):
            raise ApiError(422, "seed_required", "Pass paper_id, pmcid, or doi.")
        http = PoliteClient(settings.contact_email, client=app.state.http, pace=False)
        try:
            result = expand_citation_web(
                session,
                http,
                contact=settings.contact_email,
                paper_id=body.paper_id,
                pmcid=body.pmcid,
                doi=body.doi,
                hops=body.hops,
                queue=body.queue,
                showcase=body.showcase,
                preliminary=body.preliminary or body.showcase,
            )
        except RateLimited as exc:
            raise ApiError(429, "openalex_rate_limited", "OpenAlex asked us to slow down. Retry later.") from exc
        except UpstreamError as exc:
            raise ApiError(502, "openalex_failed", "OpenAlex did not return the citing works.") from exc
        return {
            "queued": result.get("queued", 0),
            "request_count": result.get("request_count", 0),
            "summary": result.get("summary"),
            "expansion": result.get("expansion"),
            "seed": result.get("seed"),
        }

    @app.get("/auth", response_class=HTMLResponse)
    def auth_choose(request: Request):
        github_ok = _github_ready()
        x_ok = _x_ready()
        status = 200 if github_ok or x_ok or settings.dev_auth else 503
        return templates.TemplateResponse(
            request,
            "signin.html",
            {
                "github_ready": github_ok,
                "x_ready": x_ok,
                "dev_auth": settings.dev_auth,
            },
            status_code=status,
        )

    @app.get("/auth/github", response_class=HTMLResponse)
    def github_start(request: Request, link: str = ""):
        if not _github_ready():
            return templates.TemplateResponse(
                request,
                "auth.html",
                {
                    "ready": False,
                    "token": None,
                    "dev_auth": settings.dev_auth,
                    "provider": "GitHub",
                },
                status_code=503,
            )
        state = secrets.token_urlsafe(24)
        redirect = _oauth_callback(request)
        url = httpx.URL(
            "https://github.com/login/oauth/authorize",
            params={
                "client_id": settings.github_client_id,
                "redirect_uri": redirect,
                "scope": "read:user",
                "state": state,
            },
        )
        response = RedirectResponse(str(url), status_code=302)
        _set_oauth_cookie(response, "oauth_state", state, redirect)
        if link == "1":
            _set_oauth_cookie(response, "oauth_link", "github", redirect)
        else:
            response.delete_cookie("oauth_link")
        return response

    @app.get("/auth/github/callback", response_class=HTMLResponse)
    def github_callback(
        request: Request,
        code: str = "",
        state: str = "",
        session: Session = Depends(db_session),
    ):
        if not code or not state or state != request.cookies.get("oauth_state"):
            raise ApiError(400, "oauth_state_mismatch")
        redirect = _oauth_callback(request)
        try:
            token_response = app.state.http.post(
                "https://github.com/login/oauth/access_token",
                data={
                    "client_id": settings.github_client_id,
                    "client_secret": settings.github_client_secret,
                    "code": code,
                    "redirect_uri": redirect,
                },
                headers={"Accept": "application/json", "User-Agent": "PublicPaper"},
                timeout=20.0,
            )
            access = (token_response.json() or {}).get("access_token")
            if not access:
                raise ApiError(502, "github_token_failed")
            user_response = app.state.http.get(
                "https://api.github.com/user",
                headers={
                    "Authorization": f"Bearer {access}",
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "PublicPaper",
                },
                timeout=20.0,
            )
            if user_response.status_code != 200:
                raise ApiError(502, "github_user_failed")
            profile = user_response.json()
        except ApiError:
            raise
        except httpx.HTTPError as exc:
            raise ApiError(502, "github_unreachable") from exc
        linking = request.cookies.get("oauth_link") == "github"
        current = _session_contributor(request, session)
        if linking and current is None:
            raise ApiError(401, "token_missing", "Sign in before linking a GitHub account.")
        treat_as_link = current is not None and (linking or not current.github_id)
        if treat_as_link:
            merge_page = _maybe_merge_page(request, session, current, "github", profile)
            if merge_page is not None:
                merge_page.delete_cookie("oauth_state")
                merge_page.delete_cookie("oauth_link")
                return merge_page
            contributor = link_github_identity(session, current, profile)
            raw = request.cookies.get("pp_token") or ""
            if not raw:
                contributor, raw = upsert_github_contributor(
                    session, profile, ttl_days=settings.token_ttl_days
                )
        else:
            contributor, raw = upsert_github_contributor(
                session, profile, ttl_days=settings.token_ttl_days
            )
        response = templates.TemplateResponse(
            request,
            "auth.html",
            {
                "ready": True,
                "token": raw,
                "dev_auth": settings.dev_auth,
                "tokens": list_api_tokens(session, contributor, raw) if raw else [],
                "linked": treat_as_link,
                "provider": "GitHub",
            },
        )
        if raw:
            response.set_cookie(
                "pp_token",
                raw,
                httponly=True,
                max_age=60 * 60 * 24 * 90,
                samesite="lax",
                secure=settings.base_is_https,
            )
        response.delete_cookie("oauth_state")
        response.delete_cookie("oauth_link")
        return response

    @app.get("/auth/x", response_class=HTMLResponse)
    def x_start(request: Request, link: str = ""):
        from publicpapers.x_auth import authorization_url, new_pkce_pair

        if not _x_ready():
            return templates.TemplateResponse(
                request,
                "auth.html",
                {
                    "ready": False,
                    "token": None,
                    "dev_auth": settings.dev_auth,
                    "provider": "X",
                },
                status_code=503,
            )
        state = secrets.token_urlsafe(24)
        verifier, challenge = new_pkce_pair()
        redirect = _x_oauth_callback(request)
        response = RedirectResponse(
            authorization_url(
                settings,
                redirect_uri=redirect,
                state=state,
                code_challenge=challenge,
            ),
            status_code=302,
        )
        _set_oauth_cookie(response, "x_oauth_state", state, redirect)
        _set_oauth_cookie(response, "x_oauth_verifier", verifier, redirect)
        if link == "1":
            _set_oauth_cookie(response, "oauth_link", "x", redirect)
        else:
            response.delete_cookie("oauth_link")
        return response

    @app.get("/auth/x/callback", response_class=HTMLResponse)
    def x_callback(
        request: Request,
        code: str = "",
        state: str = "",
        session: Session = Depends(db_session),
    ):
        from publicpapers.x_auth import exchange_code, fetch_x_profile

        verifier = request.cookies.get("x_oauth_verifier") or ""
        if not code or not state or state != request.cookies.get("x_oauth_state") or not verifier:
            raise ApiError(400, "oauth_state_mismatch")
        redirect = _x_oauth_callback(request)
        access = exchange_code(
            app.state.http,
            settings,
            code=code,
            redirect_uri=redirect,
            code_verifier=verifier,
        )
        profile = fetch_x_profile(app.state.http, access)
        linking = request.cookies.get("oauth_link") == "x"
        current = _session_contributor(request, session)
        if linking and current is None:
            raise ApiError(401, "token_missing", "Sign in before linking an X account.")
        treat_as_link = current is not None and (linking or not current.x_id)
        if treat_as_link:
            merge_page = _maybe_merge_page(request, session, current, "x", profile)
            if merge_page is not None:
                merge_page.delete_cookie("x_oauth_state")
                merge_page.delete_cookie("x_oauth_verifier")
                merge_page.delete_cookie("oauth_link")
                return merge_page
            contributor = link_x_identity(session, current, profile)
            raw = request.cookies.get("pp_token") or ""
            if not raw:
                contributor, raw = upsert_x_contributor(
                    session, profile, ttl_days=settings.token_ttl_days
                )
        else:
            contributor, raw = upsert_x_contributor(
                session, profile, ttl_days=settings.token_ttl_days
            )
        response = templates.TemplateResponse(
            request,
            "auth.html",
            {
                "ready": True,
                "token": raw,
                "dev_auth": settings.dev_auth,
                "tokens": list_api_tokens(session, contributor, raw) if raw else [],
                "linked": treat_as_link,
                "provider": "X",
            },
        )
        if raw:
            response.set_cookie(
                "pp_token",
                raw,
                httponly=True,
                max_age=60 * 60 * 24 * 90,
                samesite="lax",
                secure=settings.base_is_https,
            )
        response.delete_cookie("x_oauth_state")
        response.delete_cookie("x_oauth_verifier")
        response.delete_cookie("oauth_link")
        return response

    @app.post("/auth/unlink/{provider}")
    def auth_unlink(
        provider: str,
        request: Request,
        session: Session = Depends(db_session),
    ):
        contributor = _session_contributor(request, session)
        if contributor is None:
            return RedirectResponse("/auth", status_code=302)
        unlink_identity(session, contributor, provider)
        return RedirectResponse("/me", status_code=303)

    def _maybe_merge_page(request: Request, session: Session, current, provider: str, profile: dict):
        owner = find_identity_owner(session, provider, profile)
        if owner is None or owner.id == current.id or owner.merged_into_id:
            return None
        empty = contributor_is_empty(session, owner)
        session_token = _request_session_token(request)
        nonce = create_pending_merge(
            session,
            source_id=owner.id,
            target_id=current.id,
            mode="empty" if empty else "full",
            provider=provider,
            provider_id=str(profile["id"]),
            session_token=session_token,
        )
        plan = merge_preview(session, owner.id, current.id)
        response = templates.TemplateResponse(
            request,
            "merge.html",
            {
                "empty": empty,
                "provider": "GitHub" if provider == "github" else "X",
                "source": contributor_activity(session, owner),
                "target": contributor_activity(session, current),
                "plan": plan,
                "nonce": nonce,
                "error": None,
            },
        )
        _set_oauth_cookie(response, "merge_pending", nonce, settings.public_base_url)
        return response

    def _request_session_token(request: Request) -> str:
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        return (request.cookies.get("pp_token") or "").strip()

    def _pending_token(request: Request) -> str:
        return (request.cookies.get("merge_pending") or "").strip()

    async def _form_nonce(request: Request) -> str:
        raw = (await request.body()).decode("utf-8", "replace")
        values = parse_qs(raw, keep_blank_values=True)
        return str((values.get("nonce") or [""])[0])

    def _merge_error(request: Request, message: str, status: int = 409):
        return templates.TemplateResponse(
            request,
            "merge.html",
            {
                "empty": False,
                "provider": "",
                "source": {"login": "", "id": "", "submissions": 0, "leases": 0, "paper_reviews": 0, "contributions": 0, "metadata_votes": 0, "metadata_suggestions": 0, "leads": 0, "site_reports": 0, "api_tokens": 0, "test_correct": 0, "test_total": 0},
                "target": {"login": "", "id": "", "submissions": 0, "leases": 0, "paper_reviews": 0, "contributions": 0, "metadata_votes": 0, "metadata_suggestions": 0, "leads": 0, "site_reports": 0, "api_tokens": 0, "test_correct": 0, "test_total": 0},
                "plan": {"voided_submissions": []},
                "nonce": "",
                "error": message,
            },
            status_code=status,
        )

    @app.post("/auth/merge/confirm", response_class=HTMLResponse)
    async def merge_confirm(request: Request, session: Session = Depends(db_session)):
        contributor = _session_contributor(request, session)
        pending_token = _pending_token(request)
        nonce = await _form_nonce(request)
        session_token = _request_session_token(request)
        if contributor is None:
            return _merge_error(request, "Sign in before merging accounts.", 401)
        if not pending_token:
            return _merge_error(request, "That merge confirmation expired. Start the sign-in again.", 400)
        if not nonce or nonce != pending_token:
            return _merge_error(request, "The merge confirmation did not match this browser session.", 403)
        try:
            pending = consume_pending_merge(
                session,
                pending_token,
                target_id=contributor.id,
                session_token=session_token,
            )
            if pending.mode == "empty":
                transfer_empty_identity(
                    session,
                    app.state.storage,
                    source_id=pending.source_id,
                    target_id=pending.target_id,
                    actor_id=contributor.id,
                )
            else:
                merge_contributors(
                    session,
                    app.state.storage,
                    settings,
                    source_id=pending.source_id,
                    target_id=pending.target_id,
                    actor_id=contributor.id,
                )
        except ApiError as exc:
            session.rollback()
            return _merge_error(request, exc.message, exc.status)
        response = RedirectResponse("/me", status_code=303)
        response.delete_cookie("merge_pending")
        return response

    @app.post("/auth/merge/cancel")
    async def merge_cancel(request: Request, session: Session = Depends(db_session)):
        contributor = _session_contributor(request, session)
        pending_token = _pending_token(request)
        nonce = await _form_nonce(request)
        session_token = _request_session_token(request)
        if contributor is None:
            return RedirectResponse("/auth", status_code=302)
        if not pending_token or nonce != pending_token:
            return _merge_error(request, "The merge confirmation did not match this browser session.", 403)
        try:
            cancel_pending_merge(
                session,
                pending_token,
                target_id=contributor.id,
                session_token=session_token,
            )
        except ApiError as exc:
            session.rollback()
            return _merge_error(request, exc.message, exc.status)
        response = RedirectResponse("/me", status_code=303)
        response.delete_cookie("merge_pending")
        return response

    @app.post("/api/reports", status_code=201)
    def api_create_report(
        body: ReportIn,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        from publicpapers.reports import create_report

        return create_report(
            session,
            contributor,
            body.kind,
            body.message,
            paper_id=body.paper_id,
            item_id=body.item_id,
            url=body.url,
        )

    @app.get("/api/admin/reports")
    def api_admin_reports(
        status: str | None = None,
        since: str | None = None,
        _admin=Depends(require_admin),
        session: Session = Depends(db_session),
    ):
        from publicpapers.reports import list_reports

        return {"reports": list_reports(session, status=status, since=since)}

    @app.post("/api/admin/reports/{report_id}")
    def api_admin_report_status(
        report_id: str,
        body: ReportStatusIn,
        _admin=Depends(require_admin),
        session: Session = Depends(db_session),
    ):
        from publicpapers.reports import set_report_status

        return set_report_status(session, report_id, body.status)

    @app.get("/api/admin/quality")
    def api_admin_quality(
        _admin=Depends(require_admin),
        session: Session = Depends(db_session),
    ):
        from publicpapers.quality import quality_report_rows

        return {"contributors": quality_report_rows(session)}

    @app.get("/api/admin/farming")
    def api_admin_farming(
        _admin=Depends(require_admin),
        session: Session = Depends(db_session),
    ):
        from publicpapers.quality import farming_signals
        from publicpapers.service import utcnow

        return {"accounts": farming_signals(session, settings, utcnow()), "monitoring_only": True}

    @app.get("/api/admin/clusters")
    def api_admin_clusters(
        _admin=Depends(require_admin),
        session: Session = Depends(db_session),
    ):
        from publicpapers.service import list_cluster_alerts

        return {"alerts": list_cluster_alerts(session)}

    @app.post("/api/admin/clusters/{flag_id}")
    def api_admin_cluster_review(
        flag_id: str,
        body: ClusterReviewIn,
        _admin=Depends(require_admin),
        session: Session = Depends(db_session),
    ):
        from publicpapers.service import mark_cluster_reviewed_abuse, utcnow

        return mark_cluster_reviewed_abuse(
            session,
            app.state.storage,
            settings,
            flag_id,
            body.reviewed_abuse,
            utcnow(),
        )

    def _session_contributor(request: Request, session: Session):
        """The signed-in contributor, or None when the browser has no valid key."""
        header = request.headers.get("authorization", "")
        token = ""
        if header.lower().startswith("bearer "):
            token = header[7:].strip()
        elif request.cookies.get("pp_token"):
            token = request.cookies.get("pp_token", "")
        if not token:
            return None
        try:
            return contributor_from_bearer(
                session,
                settings,
                token,
                dev_created_at=request.headers.get("x-dev-github-created-at"),
                dev_github_id=request.headers.get("x-dev-github-id"),
            )
        except ApiError as exc:
            if exc.status == 401:
                return None
            raise

    @app.get("/me", response_class=HTMLResponse)
    def me_page(request: Request, session: Session = Depends(db_session)):
        contributor = _session_contributor(request, session)
        if contributor is None:
            return RedirectResponse("/auth", status_code=302)
        return templates.TemplateResponse(
            request,
            "me.html",
            {
                "contributor": contributor_public(contributor),
                "fields": FIELDS,
                "field_labels": FIELD_LABELS,
                "github_ready": _github_ready(),
                "x_ready": _x_ready(),
            },
        )

    @app.get("/me/confirmed", response_class=HTMLResponse)
    def me_confirmed_page(
        request: Request,
        page: int = 1,
        session: Session = Depends(db_session),
    ):
        contributor = _session_contributor(request, session)
        if contributor is None:
            return RedirectResponse("/auth", status_code=302)
        if page < 1:
            page = 1
        payload = contributor_confirmed_papers(session, contributor.id, page=page, limit=20)
        return templates.TemplateResponse(
            request,
            "confirmed.html",
            {
                "papers": payload["papers"],
                "page": payload["page"],
                "limit": payload["limit"],
                "total": payload["total"],
                "recorded_submissions": payload["recorded_submissions"],
                "page_count": max(1, (payload["total"] + payload["limit"] - 1) // payload["limit"]),
            },
        )

    @app.get("/my-submissions", response_class=HTMLResponse)
    def my_submissions_page(
        request: Request,
        page: int = 1,
        status: str = "",
        kind: str = "",
        verdict: str = "",
        session: Session = Depends(db_session),
    ):
        contributor = _session_contributor(request, session)
        if contributor is None:
            return RedirectResponse("/auth", status_code=302)
        if page < 1:
            page = 1
        payload = contributor_own_submissions(
            session,
            contributor.id,
            page=page,
            limit=20,
            status=status or None,
            kind=kind or None,
            verdict=verdict or None,
        )
        share_text = own_submission_share_text(payload["summary_total"], payload["confirmed_count"])
        return templates.TemplateResponse(
            request,
            "my_submissions.html",
            {
                "submissions": payload["submissions"],
                "page": payload["page"],
                "limit": payload["limit"],
                "status": payload["status"],
                "kind": payload["kind"],
                "verdict": payload["verdict"],
                "kinds": OWN_SUBMISSION_KINDS,
                "verdicts": OWN_SUBMISSION_VERDICT_OPTIONS,
                "total": payload["total"],
                "summary_total": payload["summary_total"],
                "pending_count": payload["pending_count"],
                "confirmed_count": payload["confirmed_count"],
                "filters_active": bool(payload["status"] or payload["kind"] or payload["verdict"]),
                "share_text": share_text,
                "share_url": "https://x.com/intent/tweet?text=" + quote(share_text, safe=""),
                "page_count": max(1, (payload["total"] + payload["limit"] - 1) // payload["limit"]),
            },
        )

    @app.get("/api/me/tokens")
    def api_list_tokens(
        token: str = Depends(presented_token),
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        return {"tokens": list_api_tokens(session, contributor, token)}

    @app.post("/api/me/tokens/rotate")
    def api_rotate_token(
        token: str = Depends(presented_token),
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        """Issue a new key and revoke the key used on this request."""
        return rotate_api_token(
            session, contributor, token, ttl_days=settings.token_ttl_days
        )

    @app.delete("/api/me/tokens/{token_id}")
    def api_revoke_token(
        token_id: str,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        revoke_api_token(session, contributor, token_id)
        return {"revoked": 1}

    @app.delete("/api/me/tokens")
    def api_revoke_tokens(
        keep_current: bool = False,
        token: str = Depends(presented_token),
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        """Revoke keys. keep_current=true keeps the key used on this request.

        Omitting keep_current, or sending keep_current=false, revokes every key
        for the account, including the current one.
        """
        return {"revoked": revoke_api_tokens(session, contributor, token, keep_current=keep_current)}

    @app.get("/api/me")
    def api_me(contributor=Depends(require_contributor), session: Session = Depends(db_session)):
        from publicpapers.ledger import discovery_contribution_count

        body = contributor_public(contributor)
        body["discovery_contributions"] = discovery_contribution_count(session, contributor.id)
        held = list_open_leases(session, contributor, settings)
        body["max_parallel_leases"] = held["max_parallel_leases"]
        body["open_lease_ids"] = [row["lease_id"] for row in held["open_leases"]]
        return body

    @app.get("/api/me/leases")
    def api_me_leases(
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        return list_open_leases(session, contributor, settings)

    @app.get("/api/me/confirmed")
    def api_me_confirmed(
        page: int = 1,
        limit: int = 20,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        return contributor_confirmed_papers(session, contributor.id, page=page, limit=limit)

    @app.get("/api/me/submissions")
    def api_me_submissions(
        page: int = 1,
        limit: int = 20,
        status: str = "",
        kind: str = "",
        verdict: str = "",
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        return contributor_own_submissions(
            session,
            contributor.id,
            page=page,
            limit=limit,
            status=status or None,
            kind=kind or None,
            verdict=verdict or None,
        )

    @app.get("/api/me/preferences")
    def api_get_preferences(
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        return preferences_public(session, contributor)

    @app.put("/api/me/preferences")
    async def api_preferences(
        request: Request,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        import json

        from pydantic import ValidationError

        try:
            raw = await request.json()
        except Exception as exc:
            raise ApiError(422, "bad_request", _validation_message(request.url.path)) from exc
        if not isinstance(raw, dict):
            raise ApiError(422, "bad_request", _validation_message(request.url.path))
        for key, code in (("fields", "bad_field"), ("recency", "bad_recency"), ("kinds", "bad_kind")):
            if key in raw and raw[key] is None:
                raise ApiError(
                    422,
                    code,
                    f"{key} cannot be null. Omit {key} to keep the current value.",
                )
        try:
            body = PreferencesIn.model_validate(raw)
        except ValidationError as exc:
            raise ApiError(422, "bad_request", _validation_message(request.url.path)) from exc
        def _save():
            set_preferences(contributor, body.fields, body.recency, body.kinds)
            release_stale_open_lease(session, contributor, settings)
            return preferences_public(session, contributor)

        return await run_in_threadpool(_save)

    @app.api_route("/api/items/{item_id}", methods=["GET"])
    @app.api_route("/api/items/{item_id}", methods=["HEAD"], include_in_schema=False)
    @app.api_route("/api/items/{item_id}/", methods=["GET", "HEAD"], include_in_schema=False)
    def api_item(
        item_id: str,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        del contributor
        return item_lookup(
            session,
            item_id,
            client=app.state.http,
            refresh_notices=settings.lookup_notices,
        )

    @app.post("/api/items/{item_id}/metadata-suggestions")
    def api_metadata_suggestion(
        item_id: str,
        body: MetadataSuggestionIn,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        from publicpapers.suggestions import suggest_metadata

        return suggest_metadata(
            session,
            settings,
            contributor,
            item_id,
            kind=body.kind,
            proposed_value=body.proposed_value,
            reason=body.reason,
            evidence=body.evidence,
        )

    @app.get("/api/items/{item_id}/metadata-suggestions")
    def api_list_metadata_suggestions(
        item_id: str,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        del contributor
        from publicpapers.suggestions import list_metadata_suggestions

        return list_metadata_suggestions(session, item_id)

    @app.api_route(
        "/api/items/{item_id}/metadata-suggestions/{suggestion_id}",
        methods=["DELETE"],
    )
    @app.post("/api/items/{item_id}/metadata-suggestions/{suggestion_id}/withdraw")
    def api_withdraw_suggestion(
        item_id: str,
        suggestion_id: str,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        from publicpapers.suggestions import withdraw_suggestion

        return withdraw_suggestion(session, contributor, item_id, suggestion_id)

    @app.get("/api/items/{item_id}/metadata-history")
    def api_metadata_history(
        item_id: str,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        del contributor
        from publicpapers.suggestions import metadata_history

        return metadata_history(session, item_id)

    @app.post("/api/metadata-votes")
    def api_metadata_vote(
        body: MetadataVoteIn,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        from publicpapers.suggestions import cast_metadata_vote

        return cast_metadata_vote(
            session,
            settings,
            contributor,
            lease_id=body.lease_id,
            vote=body.vote,
        )

    def _limit_assignments(
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        _limit(session, f"assignments:{contributor.id}", settings.rate_assignments_per_min)
        return contributor

    @app.post("/api/assignments")
    async def api_assign(
        request: Request,
        topic: str | None = None,
        citation_tier: str | None = None,
        include_reviews: bool = False,
        contributor=Depends(_limit_assignments),
        session: Session = Depends(db_session),
    ):
        raw = await request.body()
        if raw:
            if "application/json" not in request.headers.get("content-type", ""):
                raise ApiError(415, "json_required", "Send an empty JSON object, or no body.")
            try:
                AssignmentIn.model_validate(await request.json())
            except Exception as exc:
                raise ApiError(
                    422,
                    "assignment_is_not_selectable",
                    "An assignment body must be an empty JSON object. Preferences choose the work.",
                ) from exc
        from publicpapers.assignment_filters import parse_assignment_filter

        try:
            assignment_filter = parse_assignment_filter(topic, citation_tier)
        except ValueError as exc:
            code = str(exc)
            if code == "bad_citation_tier":
                raise ApiError(
                    422,
                    "bad_citation_tier",
                    "citation_tier must be any, cited, highly_cited, or landmark.",
                ) from exc
            raise ApiError(
                422,
                "bad_topic",
                "topic must be a broad field or a sub-category from GET /api/topics.",
            ) from exc
        def _assign():
            if include_reviews:
                from publicpapers.reviews import maybe_assign_paper_review
                from publicpapers.service import utcnow

                review = maybe_assign_paper_review(
                    session,
                    app.state.storage,
                    contributor,
                    settings,
                    utcnow(),
                    include_reviews=True,
                )
                if review is not None:
                    return JSONResponse(review)
            lease, item = assign_item(session, contributor, settings, assignment_filter)
            effective = session.info.get("effective_assignment_filter") or assignment_filter
            # Release the contributor lock before any publisher-notice HTTP.
            session.commit()
            apply_request_timeouts(session, idle=WEB_IDLE_IN_TRANSACTION)
            paper = session.get(Paper, item.paper_id)
            if settings.lookup_notices and paper is not None:
                from publicpapers.notices import ensure_paper_notices

                ensure_paper_notices(session, paper, app.state.http)
            from publicpapers.notices import stored_notices

            notices = stored_notices(session, paper.id) if paper is not None else []
            payload = assignment_payload(lease, item, paper, notices, session=session)
            from publicpapers.suggestions import assignment_metadata

            metadata = assignment_metadata(session, item)
            if metadata is not None:
                payload["metadata"] = metadata
            response = JSONResponse(payload)
            if effective is not None and getattr(effective, "widened", False) and effective.note:
                response.headers["X-Assignment-Pool"] = "widened"
                response.headers["X-Assignment-Pool-Note"] = effective.note
            return response

        return await run_in_threadpool(_assign)

    @app.post("/api/assignments/{lease_id}/release")
    async def api_release(
        lease_id: str,
        request: Request,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        reason = None
        raw = await request.body()
        if raw:
            if "application/json" not in request.headers.get("content-type", ""):
                raise ApiError(415, "json_required", "Send JSON, or an empty body.")
            try:
                body = ReleaseIn.model_validate(await request.json())
            except Exception as exc:
                raise ApiError(
                    422,
                    "bad_release_reason",
                    "reason must be skip or cannot_process, or omitted.",
                ) from exc
            reason = body.reason or None
        return await run_in_threadpool(release_lease, session, contributor, lease_id, reason)

    @app.get("/api/assignments/{lease_id}/context")
    def api_lease_context(
        lease_id: str,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        return lease_paper_context(session, app.state.storage, contributor, lease_id)

    @app.post("/api/reviews")
    async def api_submit_review(
        request: Request,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        from publicpapers.reviews import ReviewIn, accept_review
        from publicpapers.service import utcnow
        from pydantic import ValidationError

        content_type = request.headers.get("content-type", "")
        if "application/json" not in content_type:
            raise ApiError(415, "json_required", "A full-paper review expects JSON.")
        try:
            payload = await request.json()
        except Exception as exc:
            raise ApiError(422, "bad_json", "The body was not valid JSON.") from exc
        try:
            body = ReviewIn.model_validate(payload)
        except ValidationError as exc:
            details = []
            for err in exc.errors():
                loc = ".".join(str(part) for part in (err.get("loc") or ()) if part != "body")
                msg = str(err.get("msg") or "invalid")
                details.append(f"{loc}: {msg}" if loc else msg)
            listed = "; ".join(details[:8]) or "See join.txt."
            raise ApiError(
                422,
                "bad_review",
                "The review JSON did not match the Layer 2 schema. " + listed,
                extra={"fields": details},
            ) from exc
        review = accept_review(
            session,
            app.state.storage,
            settings,
            contributor,
            body,
            utcnow(),
        )
        return {
            "id": review.id,
            "paper_id": review.paper_id,
            "model_family": review.model_family,
            "status": "recorded",
        }

    def _public_reviews(session: Session, doi: str | None, pmcid: str | None):
        from publicpapers.reviews import find_public_paper, public_reviews_for_paper

        if not (doi or "").strip() and not (pmcid or "").strip():
            raise ApiError(
                422,
                "bad_doi",
                "Pass a DOI such as 10.1000/example, or a PMCID such as PMC1234567.",
            )
        paper = find_public_paper(session, doi=doi or "", pmcid=pmcid or "")
        if paper is None:
            return {"status": "unknown", "doi": doi, "pmcid": pmcid}
        if paper.confirmed_at is None:
            return {
                "status": "unconfirmed",
                "doi": paper.doi,
                "pmcid": paper.pmcid,
                "paper_id": paper.id,
            }
        return public_reviews_for_paper(session, paper, settings)

    @app.get("/api/reviews")
    def api_reviews(
        doi: str | None = None,
        pmcid: str | None = None,
        session: Session = Depends(db_session),
    ):
        return _public_reviews(session, doi, pmcid)

    @app.get("/api/papers/reviews")
    def api_paper_reviews(
        doi: str | None = None,
        pmcid: str | None = None,
        session: Session = Depends(db_session),
    ):
        return _public_reviews(session, doi, pmcid)

    def _limit_submissions(
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        _limit(session, f"submissions:{contributor.id}", settings.rate_submissions_per_min)
        return contributor

    @app.post("/api/submissions")
    def api_submit(
        body: SubmissionIn,
        contributor=Depends(_limit_submissions),
        session: Session = Depends(db_session),
    ):
        submission = accept_submission(
            session,
            app.state.storage,
            settings,
            contributor,
            app.state.resolver,
            lease_id=body.lease_id,
            model=body.model,
            quote=body.quote,
            extraction=body.extraction,
            extractions=body.extractions,
            bot_label=body.label,
            benign_explanations_checked=body.benign_explanations_checked,
            disproval_note=body.disproval_note,
        )
        return submission_outcome(session, submission)

    @app.post("/api/submissions/{submission_id}/label")
    def api_amend_label(
        submission_id: str,
        body: LabelIn,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        return amend_own_submission_label(
            session,
            app.state.storage,
            contributor,
            submission_id,
            body.label,
        )

    @app.post("/api/submissions/{submission_id}/withdraw")
    async def api_withdraw_submission(
        submission_id: str,
        request: Request,
        session: Session = Depends(db_session),
    ):
        # Off, this path is absent. A missing route is 404 before auth, matching
        # the service before contributor withdrawal existed.
        if not settings.self_withdraw:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        token = presented_token(request)
        contributor = contributor_from_bearer(
            session,
            settings,
            token,
            dev_created_at=request.headers.get("x-dev-github-created-at"),
            dev_github_id=request.headers.get("x-dev-github-id"),
        )
        try:
            payload = await request.json()
        except Exception as exc:
            raise ApiError(
                422,
                "bad_request",
                "Send JSON with reason. reason needs at least 10 characters.",
            ) from exc
        try:
            body = WithdrawIn.model_validate(payload)
        except Exception as exc:
            raise ApiError(
                422,
                "bad_request",
                "Send JSON with reason. reason needs at least 10 characters.",
            ) from exc
        return withdraw_own_submission(
            session,
            app.state.storage,
            settings,
            contributor,
            submission_id,
            body.reason,
        )

    @app.get("/api/submissions/{submission_id}")
    def api_submission(
        submission_id: str,
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        return submission_for_contributor(session, contributor, submission_id)

    def _limit_intake(
        contributor=Depends(require_contributor),
        session: Session = Depends(db_session),
    ):
        _limit(session, f"intake:{contributor.id}", settings.rate_intake_per_min)
        return contributor

    @app.post("/api/intake")
    async def api_intake(
        request: Request,
        contributor=Depends(_limit_intake),
        session: Session = Depends(db_session),
    ):
        content_type = request.headers.get("content-type", "")
        if "multipart/" in content_type or "application/octet-stream" in content_type:
            raise ApiError(415, "files_are_not_accepted", "Send a pmcid, doi, or url. Files are not accepted.")
        if "application/json" not in content_type:
            raise ApiError(415, "json_required", "Intake expects JSON with pmcid, doi, or url.")
        try:
            payload = await request.json()
        except Exception as exc:
            raise ApiError(422, "bad_json", "The body was not valid JSON.") from exc
        try:
            body = IntakeIn.model_validate(payload)
        except Exception as exc:
            raise ApiError(
                422,
                "bad_identifier",
                "Send pmcid, doi, or url as strings.",
            ) from exc
        def _ingest():
            paper = ingest_identifier(
                session,
                app.state.storage,
                settings,
                pmcid=body.pmcid,
                doi=body.doi,
                url=body.url,
                client=app.state.http,
            )
            from sqlalchemy import func, select
            from publicpapers.models import Item

            count = session.scalar(select(func.count()).select_from(Item).where(Item.paper_id == paper.id))
            return {
                "paper_id": paper.id,
                "pmcid": paper.pmcid,
                "doi": paper.doi,
                "item_count": int(count or 0),
                "content_hash": paper.content_hash,
                "status": "confirmed" if paper.confirmed_at else "unconfirmed",
            }

        return await run_in_threadpool(_ingest)

    @app.get("/api/papers")
    def api_paper(
        doi: str | None = None,
        page: int = 1,
        limit: int = 20,
        session: Session = Depends(db_session),
    ):
        if doi is None:
            return list_confirmed_papers(session, page=page, limit=limit)
        if not doi.strip():
            raise ApiError(
                422,
                "bad_doi",
                "Pass a DOI such as 10.1000/example, or omit doi to list confirmed papers.",
            )
        _refresh_paper_notices(session, doi)
        return public_paper(session, doi)

    @app.get("/api/leaderboard")
    def api_leaderboard(window: str = "all", view: str = "", session: Session = Depends(db_session)):
        name, since = parse_leaderboard_window(window)
        rank_view = "quality" if (view or "").strip().lower() == "quality" or settings.leaderboard_quality_rank else "default"
        snapshot_seconds = settings.homepage_snapshot_seconds
        if rank_view == "default" and snapshot_seconds > 0:
            contributors = snapshot_leaderboard(
                session,
                name,
                cache_seconds=snapshot_seconds,
                session_factory=app.state.Session,
            )
        else:
            contributors = leaderboard_rows(
                session,
                since=since,
                window=name,
                cache_seconds=settings.stats_cache_seconds,
                settings=settings,
                view=rank_view,
            )
        payload = {"window": name, "contributors": contributors}
        if rank_view == "quality":
            payload["view"] = "quality"
        return JSONResponse(
            payload,
            headers=_public_json_cache_headers(snapshot_seconds, settings.stats_cache_seconds),
        )

    return app


_EVIDENCE_LABELS = {
    "check": "Check",
    "consistent": "Agrees with the printed values",
    "mean": "Mean",
    "n": "N",
    "sd": "SD",
    "p_reported": "Reported p-value",
    "p_recomputed": "Recomputed p-value",
    "statistic": "Test statistic",
    "df": "Degrees of freedom",
    "test": "Test",
    "resolved": "Resolved",
    "retracted": "Retracted",
    "doi": "DOI",
    "record_year": "Record year",
    "record_title": "Record title",
    "summary": "Summary",
}


def evidence_rows(evidence: dict) -> list[tuple[str, str]]:
    rows = []
    for key, value in evidence.items():
        if key in {"summary", "permalink"}:
            continue
        if isinstance(value, list):
            if value and isinstance(value[0], dict):
                shown = "; ".join(str(item.get("summary") or item) for item in value)
            else:
                shown = ", ".join(str(item) for item in value)
        elif isinstance(value, bool):
            shown = "Yes" if value else "No"
        else:
            shown = str(value)
        label = _EVIDENCE_LABELS.get(key, key.replace("_", " "))
        rows.append((label, shown))
    return rows


templates.env.globals["is_flag"] = is_flag
templates.env.globals["is_citation_note"] = is_citation_note
templates.env.globals["is_substantive_flag"] = is_substantive_flag
templates.env.globals["label_text"] = label_text
templates.env.globals["label_detail"] = LABEL_DETAIL
templates.env.globals["evidence_rows"] = evidence_rows
from publicpapers.benign import benign_text

templates.env.globals["benign_text"] = benign_text
