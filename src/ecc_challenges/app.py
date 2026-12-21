"""Public website and stateless HTTPS worker API."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
import logging
import json
from pathlib import Path
import secrets
from urllib.parse import parse_qs

from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.starlette_client import OAuth
import boto3
import httpx
from botocore.config import Config
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from markupsafe import Markup
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from .db import Database
from .account_api import create_router as create_account_router
from .catalog import BY_ID, CHALLENGES, SOURCE_DATE, SOURCE_URL
from .multicurve.instances import get_instance
from .protocol import (CAMPAIGN, WALK_ID, DP_WEIGHT, DP_WEIGHTS, RECOMMENDED_DP_WEIGHT,
                       RECORD_BYTES, MAX_BATCH_BYTES, MAX_CHECKPOINT_BYTES)
from .security import new_csrf
from .service import Service, Rejected
from .settings import Settings
from .storage import Storage
from .status import StatusReader
from .results import PUBLISHED_RESULTS, SOLVED_DATES, create_results_router
from .leaderboard import LeaderboardReader
from .pages import create_pages_router

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
TEMPLATES.env.globals["level_labels"] = {"exercise": "Exercise", "level_i": "Level I", "level_ii": "Level II"}
TEMPLATES.env.globals["solved_dates"] = SOLVED_DATES
TEMPLATES.env.globals["solved_by"] = {campaign: who for campaign, (_, who, _) in PUBLISHED_RESULTS.items()}


def pow2(log2: float | None, places: int = 1, title: str | None = None) -> Markup | str:
    """A base-2 exponent such as 60.85 as 2<sup>60.9</sup>, with an optional tooltip."""
    if log2 is None:
        return "—"
    value = Markup("2<sup>{:.{}f}</sup>").format(log2, places)
    return Markup('<span title="{}">{}</span>').format(title, value) if title else value


def duration(hours: float | None) -> str:
    if hours is None:
        return "—"
    for size, unit in ((24 * 365.25, "years"), (24, "days"), (1, "hours")):
        if hours >= size:
            value = hours / size
            return f"{value:,.0f} {unit}" if value >= 100 else f"{value:.1f} {unit}"
    return f"{hours * 60:.0f} minutes"


def percent(value: float | None) -> str:
    if value is None:
        return "—"
    if value == 0 or value >= 10:
        return f"{value:.1f}%" if value < 1000 else f"{value:,.0f}%"
    return f"{value:.2f}%" if value >= 0.01 else "<0.01%"


def ago(moment: datetime | None) -> str:
    if moment is None:
        return "never"
    seconds = max(0, (datetime.now(timezone.utc) - moment).total_seconds())
    if seconds < 60:
        return "just now"
    text = duration(seconds / 3600).replace(".0 ", " ")
    if text.startswith("1 "):
        text = text[:-1]  # "1 minute", "1 hour", "1 day", "1 year"
    return text + " ago"


TEMPLATES.env.filters["pow2"] = pow2
TEMPLATES.env.filters["ago"] = ago
TEMPLATES.env.filters["utcstamp"] = lambda value: value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
TEMPLATES.env.filters["isoago"] = lambda value: ago(datetime.fromisoformat(value))
TEMPLATES.env.filters["percent"] = percent
TEMPLATES.env.filters["longdate"] = lambda value: date.fromisoformat(value).strftime("%d %B %Y").lstrip("0")
TEMPLATES.env.filters["duration"] = duration
GTM = "https://www.googletagmanager.com https://*.googletagmanager.com"
GOOGLE_ANALYTICS = "https://*.google-analytics.com"
ERROR_TITLES = {401: "Sign in required", 403: "Not allowed", 404: "Page not found", 429: "Slow down",
                502: "Sign-in unavailable"}
# Images the templates reference, served from the package by name only.
ASSETS = {p.name: p.read_bytes() for p in (Path(__file__).parent / "assets").glob("*.png")}
# One-line installers for the native worker: curl ... | sh and irm ... | iex.
INSTALLERS = {p.name: p.read_text() for p in (Path(__file__).parent / "install").glob("install.*")}
ROBOTS = "User-agent: *\nDisallow: /dashboard\nDisallow: /keys\nDisallow: /auth/\nDisallow: /v1/\nDisallow: /v2/\n"
LOG = logging.getLogger(__name__)


async def limited_body(request: Request, limit: int) -> bytes:
    length = request.headers.get("content-length")
    if length is not None:
        try:
            if int(length) > limit:
                raise Rejected(413, "request body too large")
        except ValueError:
            raise Rejected(400, "invalid Content-Length") from None
    parts = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise Rejected(413, "request body too large")
        parts.append(chunk)
    return b"".join(parts)


def declared_binary_length(request: Request, limit: int) -> int:
    value = request.headers.get("content-length")
    if value is None:
        raise Rejected(411, "Content-Length is required for binary uploads")
    try:
        length = int(value)
    except ValueError:
        raise Rejected(400, "invalid Content-Length") from None
    if length < 0 or length > limit:
        raise Rejected(413, "request body too large")
    return length


def bearer_value(request: Request) -> str:
    value = request.headers.get("authorization", "")
    if not value.startswith("Bearer ") or len(value) > 160:
        raise Rejected(401, "API key required")
    return value[7:]


def client_os(request: Request) -> str:
    """Which setup tab the dashboard opens first, from the browser's platform."""
    agent = request.headers.get("user-agent", "")
    if "Windows" in agent:
        return "windows"
    if "Macintosh" in agent or "Mac OS X" in agent:
        return "macos"
    return "linux"


def require_session(request: Request) -> int:
    account_id = request.session.get("github_id")
    if not isinstance(account_id, int) or account_id <= 0:
        raise Rejected(401, "sign in to manage API keys")
    return account_id


async def form_values(request: Request) -> dict[str, str]:
    if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
        raise Rejected(415, "form content type required")
    raw = await limited_body(request, 4096)
    try:
        values = parse_qs(raw.decode("utf-8"), keep_blank_values=True, strict_parsing=True)
    except (UnicodeDecodeError, ValueError):
        raise Rejected(400, "invalid form body") from None
    if any(len(v) != 1 for v in values.values()):
        raise Rejected(400, "duplicate form value")
    return {k: v[0] for k, v in values.items()}


def require_csrf(request: Request, supplied: str | None) -> None:
    expected = request.session.get("csrf")
    if not isinstance(expected, str) or not supplied or not secrets.compare_digest(expected, supplied):
        raise Rejected(403, "invalid form token")


def create_app(settings: Settings | None = None, *, db=None, storage=None) -> FastAPI:
    settings = settings or Settings.from_env()
    database = db or Database(settings.database_url)
    if storage is None:
        s3 = boto3.client("s3", region_name=settings.region, config=Config(signature_version="s3v4"))
        sqs = boto3.client("sqs", region_name=settings.region)
        storage = Storage(s3, sqs, settings.bucket, settings.stream_id)
    service = Service(database, storage, settings)
    multicurve_enabled = getattr(settings, "multicurve_enabled", False)
    status_reader = StatusReader(database, multicurve_enabled=multicurve_enabled)
    leaderboard_reader = LeaderboardReader(database, multicurve_enabled=multicurve_enabled)
    oauth = OAuth()
    oauth.register(
        name="github", client_id=settings.github_client_id,
        client_secret=settings.github_client_secret,
        access_token_url="https://github.com/login/oauth/access_token",
        authorize_url="https://github.com/login/oauth/authorize",
        api_base_url="https://api.github.com/",
    )

    @asynccontextmanager
    async def lifespan(_app):
        if db is None:
            await run_in_threadpool(database.open)
        yield
        if db is None:
            await run_in_threadpool(database.close)

    app = FastAPI(title="ECC Challenges", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.include_router(create_results_router(TEMPLATES))
    app.include_router(create_pages_router(TEMPLATES))
    app.include_router(create_account_router(service, leaderboard_reader,
                                             multicurve_enabled=multicurve_enabled))
    app.add_middleware(SessionMiddleware, secret_key=settings.session_secret,
                       session_cookie="ecc_session", https_only=True, same_site="lax", max_age=86400)
    app.state.service = service
    app.state.settings = settings
    app.state.oauth = oauth
    if multicurve_enabled or getattr(settings, "multicurve_canary_keys", ()):
        from .multicurve.api import create_router
        app.include_router(create_router(service, database, storage, settings))
    checkpoint_slots = asyncio.Semaphore(1)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        request.state.csp_nonce = secrets.token_urlsafe(32)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        # Google Tag Manager with GA4, plus Tag Manager preview mode, as listed in
        # Google's CSP guide (developers.google.com/tag-platform/security/guides/csp).
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; "
            f"script-src 'self' 'nonce-{request.state.csp_nonce}' {GTM} https://tagmanager.google.com; "
            f"style-src 'unsafe-inline' {GTM} https://tagmanager.google.com https://fonts.googleapis.com; "
            f"img-src 'self' data: {GTM} {GOOGLE_ANALYTICS} https://ssl.gstatic.com https://www.gstatic.com; "
            f"connect-src 'self' {GTM} {GOOGLE_ANALYTICS} https://*.analytics.google.com; "
            "font-src https://fonts.gstatic.com data:; "
            f"frame-src {GTM}"
        )
        return response

    @app.exception_handler(Rejected)
    async def rejected(request: Request, exc: Rejected):
        headers = {"Cache-Control": "no-store"}
        if exc.retry_after:
            headers["Retry-After"] = str(exc.retry_after)
        if request.url.path.startswith(("/v1/", "/v2/")) or request.url.path == "/health":
            return JSONResponse({"error": str(exc)}, status_code=exc.status, headers=headers)
        return error_page(request, exc.status, str(exc), headers)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith(("/v1/", "/v2/")) or request.url.path == "/health":
            return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers)
        message = "there is nothing at this address" if exc.status_code == 404 else str(exc.detail).lower()
        return error_page(request, exc.status_code, message, exc.headers)

    def error_page(request: Request, status: int, message: str, headers=None):
        return TEMPLATES.TemplateResponse(request, "error.html",
                                          {"message": message, "status_code": status,
                                           "title": ERROR_TITLES.get(status)},
                                          status_code=status, headers=headers)

    @app.get("/health")
    async def health():
        def check():
            with database.connection() as conn:
                conn.execute("SELECT 1")
            return {"ok": True}
        return await run_in_threadpool(check)

    @app.get("/robots.txt", response_class=PlainTextResponse)
    async def robots():
        return PlainTextResponse(ROBOTS, headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/assets/live.js")
    async def live_script():
        return Response((Path(__file__).parent / "assets/live.js").read_text(),
                        media_type="text/javascript", headers={"Cache-Control": "public, max-age=300"})

    @app.get("/assets/ui.js")
    async def ui_script():
        return Response((Path(__file__).parent / "assets/ui.js").read_text(),
                        media_type="text/javascript", headers={"Cache-Control": "public, max-age=300"})

    @app.get("/assets/{name}")
    async def asset(name: str):
        if name not in ASSETS:
            raise StarletteHTTPException(404)
        return Response(ASSETS[name], media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/install.sh", response_class=PlainTextResponse)
    @app.get("/install.ps1", response_class=PlainTextResponse)
    async def installer(request: Request):
        return PlainTextResponse(INSTALLERS[request.url.path.lstrip("/")],
                                 headers={"Cache-Control": "public, max-age=300"})

    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request):
        try:
            snapshot = await run_in_threadpool(status_reader.read)
        except Exception:
            LOG.exception("public status snapshot failed")
            snapshot = None
        return TEMPLATES.TemplateResponse(request, "home.html", {"signed_in": bool(request.session.get("github_id")),
                                          "challenges": CHALLENGES, "catalog_source": SOURCE_URL,
                                          "catalog_date": SOURCE_DATE, "snapshot": snapshot,
                                          "multicurve_enabled": multicurve_enabled},
                                          headers={"Cache-Control": "private, no-store"})

    @app.get("/status", response_class=HTMLResponse)
    async def status_page(request: Request):
        try:
            snapshot = await run_in_threadpool(status_reader.read)
        except Exception:
            LOG.exception("public status snapshot failed")
            snapshot = None
        return TEMPLATES.TemplateResponse(request, "status.html",
                                          {"snapshot": snapshot, "challenges": CHALLENGES,
                                           "catalog_source": SOURCE_URL},
                                          headers={"Cache-Control": "public, max-age=30"})

    @app.get("/leaderboard", response_class=HTMLResponse)
    async def leaderboard_page(request: Request):
        try:
            board = await run_in_threadpool(leaderboard_reader.read)
        except Exception:
            LOG.exception("leaderboard failed")
            board = None
        open_challenges = [c for c in CHALLENGES if not c.solved_in_2009]
        return TEMPLATES.TemplateResponse(request, "leaderboard.html",
                                          {"board": board,
                                           "names": {challenge.id: challenge.public()["name"]
                                                     for challenge in CHALLENGES},
                                           "open_ids": [c.id for c in open_challenges],
                                           "open_total": len(open_challenges)},
                                          headers={"Cache-Control": "public, max-age=60"})

    @app.get("/pollard-rho", response_class=HTMLResponse)
    async def rho_page(request: Request):
        try:
            snapshot = await run_in_threadpool(status_reader.read)
        except Exception:
            LOG.exception("public status snapshot failed for the rho page")
            snapshot = None
        return TEMPLATES.TemplateResponse(request, "rho.html",
                                          {"snapshot": snapshot, "catalog_source": SOURCE_URL},
                                          headers={"Cache-Control": "private, max-age=300"})

    @app.get("/challenges/{campaign_id}", response_class=HTMLResponse)
    async def challenge_page(request: Request, campaign_id: str):
        challenge = BY_ID.get(campaign_id.lower())
        if challenge is None:
            raise StarletteHTTPException(404, "Challenge not found")
        try:
            snapshot = await run_in_threadpool(status_reader.read)
        except Exception:
            LOG.exception("public status snapshot failed for challenge page")
            snapshot = None
        row = (next((item for item in snapshot["campaigns"] if item["id"] == challenge.id), None)
               if snapshot else None)
        return TEMPLATES.TemplateResponse(request, "challenge.html", {
            "challenge": challenge,
            "challenges": CHALLENGES,
            "status": row,
            "parameters": get_instance(challenge.id).public(),
            "catalog_source": SOURCE_URL,
            "catalog_date": SOURCE_DATE,
            "multicurve_enabled": multicurve_enabled,
        }, headers={"Cache-Control": "private, no-store"})

    @app.get("/v1/status")
    async def status_json():
        try:
            snapshot = await run_in_threadpool(status_reader.read)
        except Exception:
            LOG.exception("public status snapshot failed")
            raise Rejected(503, "status snapshot is temporarily unavailable", 60) from None
        return JSONResponse(snapshot, headers={"Cache-Control": "public, max-age=30"})

    @app.get("/auth/github")
    async def auth_start(request: Request):
        campaign = request.query_params.get("campaign", CAMPAIGN)
        if campaign not in BY_ID:
            raise Rejected(400, "unknown campaign")
        request.session["login_campaign"] = campaign
        return await oauth.github.authorize_redirect(request, settings.public_origin + "/auth/callback")

    @app.get("/auth/callback")
    async def auth_callback(request: Request):
        try:
            token = await oauth.github.authorize_access_token(request)
        except OAuthError as exc:
            # GitHub reports a declined authorization as ?error=access_denied; a stale or
            # replayed callback has no matching state in the session. Anything else
            # (incorrect_client_credentials, bad_verification_code) is a deployment fault.
            if exc.error == "access_denied":
                raise Rejected(400, "GitHub sign-in was cancelled; start again from the challenge page") from None
            if exc.error == "mismatching_state":
                raise Rejected(400, "the sign-in attempt expired; start again from the challenge page") from None
            LOG.error("github token exchange failed: %s: %s", exc.error, exc.description)
            raise Rejected(502, "GitHub sign-in is misconfigured on this server; "
                                "please let the operators know") from None
        try:
            response = await oauth.github.get("user", token=token)
            response.raise_for_status()
            profile = response.json()
            account_id, login = int(profile["id"]), str(profile["login"])
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            LOG.error("github profile lookup failed: %s", type(exc).__name__)
            raise Rejected(502, "GitHub did not return a usable profile; try again later") from None
        await run_in_threadpool(service.upsert_account, account_id, login)
        campaign = request.session.get("login_campaign", CAMPAIGN)
        if campaign not in BY_ID:
            campaign = CAMPAIGN
        request.session.clear()
        request.session.update({"github_id": account_id, "login": login, "csrf": new_csrf()})
        return RedirectResponse("/dashboard?campaign=" + campaign, status_code=303)

    @app.post("/logout")
    async def logout(request: Request):
        values = await form_values(request)
        require_csrf(request, values.get("csrf"))
        request.session.clear()
        return RedirectResponse("/", status_code=303)

    async def dashboard_page(request: Request, account_id: int, issued: str | None,
                             campaign: str, dp_weight: int):
        keys = await run_in_threadpool(service.account_keys, account_id)
        try:
            leaderboard_visible = await run_in_threadpool(service.leaderboard_visible, account_id)
        except Exception:
            LOG.exception("dashboard leaderboard setting failed")
            leaderboard_visible = None
        try:
            activity = await run_in_threadpool(service.account_runs, account_id,
                                               include_generic=multicurve_enabled)
        except Exception:
            LOG.exception("dashboard run activity failed")
            activity = None
        try:
            snapshot = await run_in_threadpool(status_reader.read)
            campaign_status = next((row for row in snapshot["campaigns"] if row["id"] == campaign), None)
        except Exception:
            LOG.exception("dashboard challenge progress failed")
            campaign_status = None
        return TEMPLATES.TemplateResponse(request, "dashboard.html",
            {"campaign_status": campaign_status, "live_as_of": datetime.now(timezone.utc).isoformat(),
             "live_url": f"/dashboard?campaign={campaign}&dp_weight={dp_weight}",
             "login": request.session.get("login"), "keys": keys,
             "leaderboard_visible": leaderboard_visible,
             "csrf": request.session["csrf"], "issued": issued, "activity": activity,
             "names": {challenge.id: challenge.public()["name"] for challenge in CHALLENGES},
             "worker_image": settings.public_worker_image, "challenges": CHALLENGES,
             "cpu_worker_image": getattr(settings, "public_cpu_worker_image", ""),
             "multicurve_enabled": multicurve_enabled, "client_os": client_os(request),
             "selected_dp_weight": dp_weight, "recommended_dp_weight": RECOMMENDED_DP_WEIGHT,
             "sigma_dp_weights": sorted(DP_WEIGHTS, reverse=True), "selected_campaign": campaign},
            headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})

    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard(request: Request, dp_weight: int = RECOMMENDED_DP_WEIGHT):
        account_id = require_session(request)
        if dp_weight not in DP_WEIGHTS:
            choices = ", ".join(f"DP{weight}" for weight in sorted(DP_WEIGHTS))
            raise Rejected(400, f"that distinguished-point threshold is not offered; choose {choices}")
        if "csrf" not in request.session:
            request.session["csrf"] = new_csrf()
        requested = request.query_params.get("campaign", CAMPAIGN)
        campaign = requested if multicurve_enabled and requested in BY_ID else CAMPAIGN
        return await dashboard_page(request, account_id, None, campaign, dp_weight)

    @app.get("/dashboard/workers/{protocol}/{run_id}", response_class=HTMLResponse)
    async def worker_page(request: Request, protocol: str, run_id: str):
        account_id = require_session(request)
        run = await run_in_threadpool(service.worker_detail, account_id, protocol, run_id,
                                     include_generic=multicurve_enabled)
        return TEMPLATES.TemplateResponse(request, "worker.html",
            {"run": run, "name": BY_ID[run["campaign"]].public()["name"],
             "live_as_of": datetime.now(timezone.utc).isoformat()},
            headers={"Cache-Control": "private, no-store"})

    @app.post("/keys", response_class=HTMLResponse)
    async def create_key(request: Request):
        account_id = require_session(request)
        values = await form_values(request)
        require_csrf(request, values.get("csrf"))
        issued = await run_in_threadpool(service.create_key, account_id, values.get("label", ""))
        campaign = values.get("campaign", CAMPAIGN)
        campaign = campaign if multicurve_enabled and campaign in BY_ID else CAMPAIGN
        return await dashboard_page(request, account_id, issued, campaign, RECOMMENDED_DP_WEIGHT)

    @app.post("/account/leaderboard")
    async def leaderboard_setting(request: Request):
        account_id = require_session(request)
        values = await form_values(request)
        require_csrf(request, values.get("csrf"))
        await run_in_threadpool(service.set_leaderboard_visible, account_id, values.get("visible") == "1")
        leaderboard_reader.invalidate()
        return RedirectResponse("/dashboard#leaderboard", status_code=303)

    @app.post("/keys/{key_id}/revoke")
    async def revoke_key(request: Request, key_id: str):
        account_id = require_session(request)
        values = await form_values(request)
        require_csrf(request, values.get("csrf"))
        await run_in_threadpool(service.revoke_key, account_id, key_id)
        return RedirectResponse("/dashboard", status_code=303)

    @app.get("/v1/campaigns")
    async def campaigns():
        return {"source_url": SOURCE_URL, "source_date": SOURCE_DATE,
                "worker_image": settings.public_worker_image,
                "cpu_worker_image": getattr(settings, "public_cpu_worker_image", ""),
                "multicurve_enabled": multicurve_enabled,
                "campaigns": [challenge.public(multicurve_enabled) for challenge in CHALLENGES]}

    @app.get("/v1/config")
    async def config(campaign: str = CAMPAIGN):
        challenge = BY_ID.get(campaign)
        if challenge is None:
            raise Rejected(404, "unknown campaign")
        if challenge.contribution != "ecc2k130_gpu_v1":
            raise Rejected(409, "this campaign has no compatible worker and verifier yet")
        return {"campaign": CAMPAIGN, "walk_id": WALK_ID,
                "dp_weight": DP_WEIGHT, "supported_dp_weights": list(DP_WEIGHTS),
                "recommended_dp_weight": RECOMMENDED_DP_WEIGHT, "record_bytes": RECORD_BYTES,
                "max_batch_bytes": MAX_BATCH_BYTES}

    @app.post("/v1/heartbeat")
    async def heartbeat(request: Request):
        # Shared by both worker protocols; a ping never counts as point activity.
        body = await limited_body(request, 1024)
        if body:
            if request.headers.get("content-type", "").split(";")[0] != "application/json":
                raise Rejected(413, "legacy heartbeat body is not used")
            try:
                report = json.loads(body)
            except (ValueError, UnicodeDecodeError):
                raise Rejected(400, "invalid health report") from None
        key = await run_in_threadpool(service.authenticate, bearer_value(request), heartbeat=True)
        if body:
            await run_in_threadpool(service.record_heartbeat, key, report)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @app.post("/v1/register")
    async def register(request: Request):
        if await limited_body(request, 0):
            raise Rejected(400, "registration body is not used")
        if request.headers.get("x-campaign-id", CAMPAIGN) != CAMPAIGN:
            raise Rejected(409, "this campaign has no compatible worker and verifier yet")
        key = await run_in_threadpool(service.authenticate, bearer_value(request))
        try:
            dp_weight = int(request.headers.get("x-dp-weight", str(DP_WEIGHT)))
        except ValueError:
            raise Rejected(400, "invalid reporting threshold") from None
        if request.headers.get("x-walk-id", WALK_ID) != WALK_ID:
            raise Rejected(409, "this endpoint accepts only the legacy sigma walk")
        result = await run_in_threadpool(service.register, key, request.headers.get("x-registration-id", ""), dp_weight)
        return JSONResponse(result, status_code=201, headers={"Cache-Control": "no-store"})

    @app.get("/v1/runs/{run_id}")
    async def run_status(request: Request, run_id: int):
        key = await run_in_threadpool(service.authenticate, bearer_value(request))
        result = await run_in_threadpool(service.run_status, key, run_id)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @app.post("/v1/runs/{run_id}/dps")
    async def upload_dps(request: Request, run_id: int, offset: int):
        if request.headers.get("content-type", "").split(";")[0] != "application/octet-stream":
            raise Rejected(415, "binary content type required")
        length = declared_binary_length(request, MAX_BATCH_BYTES)
        key = await run_in_threadpool(service.authenticate, bearer_value(request),
                                      max(1, (length + 65535) // 65536))
        data = await limited_body(request, MAX_BATCH_BYTES)
        if len(data) != length:
            raise Rejected(400, "body length differs from Content-Length")
        result = await run_in_threadpool(service.upload_batch, key, run_id, offset, data)
        return JSONResponse(result, status_code=201, headers={"Cache-Control": "no-store"})

    @app.post("/v1/runs/{run_id}/checkpoint")
    async def upload_checkpoint(request: Request, run_id: int, offset: int):
        if request.headers.get("content-type", "").split(";")[0] != "application/octet-stream":
            raise Rejected(415, "binary content type required")
        length = declared_binary_length(request, MAX_CHECKPOINT_BYTES)
        key = await run_in_threadpool(service.authenticate, bearer_value(request),
                                      max(1, (length + 2097151) // 2097152))
        async with checkpoint_slots:
            data = await limited_body(request, MAX_CHECKPOINT_BYTES)
            if len(data) != length:
                raise Rejected(400, "body length differs from Content-Length")
            result = await run_in_threadpool(service.upload_checkpoint, key, run_id, offset, data)
        return JSONResponse(result, status_code=201, headers={"Cache-Control": "no-store"})

    @app.get("/v1/runs/{run_id}/checkpoint")
    async def download_checkpoint(request: Request, run_id: int):
        key = await run_in_threadpool(service.authenticate, bearer_value(request))
        body, offset = await run_in_threadpool(service.download_checkpoint, key, run_id)
        return Response(body, media_type="application/octet-stream",
                        headers={"X-DP-Cursor": str(offset), "Cache-Control": "no-store"})

    return app
