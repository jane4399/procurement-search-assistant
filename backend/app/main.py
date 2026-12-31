"""Same-origin REST service for the lightweight procurement assistant."""
from contextlib import asynccontextmanager
import hmac
import logging
import os
from pathlib import Path
import sqlite3
import time
import uuid

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from starlette.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import database

load_dotenv(Path(__file__).resolve().parents[1] / ".env.local", override=False)

from . import assistant, auth, email_sync, followups, schedule, search, sourcing, tracking
from .matching import engine_status

LOGGER = logging.getLogger("procurement.api")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
MAX_BODY_BYTES = 128 * 1024
READ_ONLY_POSTS = {"/api/v1/search", "/api/v1/assistant/ask", "/api/v1/email-sync/preview"}


@asynccontextmanager
async def lifespan(app):
    auth.validate_configuration()
    database.init_db(seed=getattr(app.state, "demo_seed", None))
    schedule.ensure_tables()
    yield


app = FastAPI(title="Procurement Search API", version="1.0.0", lifespan=lifespan,
              description="Explainable sourcing, append-only feedback, and read-only vessel schedule snapshots.")


@app.middleware("http")
async def guard_request(request: Request, call_next):
    # One outer response boundary: security checks may return early only from
    # guard_and_dispatch, so they cannot skip request correlation or headers.
    request_id = str(uuid.uuid4())
    request.state.request_id = request_id
    start = time.perf_counter()
    is_api = request.url.path.startswith(("/api/", "/docs", "/redoc")) or request.url.path == "/openapi.json"
    try:
        response = await guard_and_dispatch(request, call_next, is_api=is_api)
    except sqlite3.OperationalError as exc:
        # Authentication queries run outside FastAPI's route exception handler.
        # Give them the same classification without bypassing authentication.
        response = await database_unavailable(request, exc)
    except Exception:
        # Errors raised before a response exists (including in authentication)
        # otherwise reach ServerErrorMiddleware outside this header boundary.
        # Keep the original traceback on the server, never in the response.
        LOGGER.exception("unhandled request failure: request_id=%s", request_id,
                         extra={"request_id": request_id})
        response = JSONResponse({"detail": "Internal server error"}, status_code=500)
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    if is_api:
        response.headers["Cache-Control"] = "no-store"
    LOGGER.info("request_id=%s method=%s path=%s status=%s duration_ms=%.1f", request_id,
                request.method, request.url.path, response.status_code, (time.perf_counter() - start) * 1000)
    return response


async def guard_and_dispatch(request: Request, call_next, *, is_api: bool):
    api_key = os.getenv("PROCUREMENT_API_KEY", "")
    public_health = request.url.path == "/api/v1/health" and request.method == "GET"
    request.state.trusted_proxy = False
    request.state.user = None
    if is_api and not public_health:
        if api_key and not hmac.compare_digest(request.headers.get("x-api-key", "").encode(), api_key.encode()):
            return JSONResponse({"detail": "API key required"}, status_code=401)
        request.state.trusted_proxy = bool(api_key)
        # Without a key this service is local-only, including behind a proxy.
        peer = request.client.host if request.client else ""
        forwarded = any(header in request.headers for header in ("forwarded", "x-forwarded-for", "cf-connecting-ip"))
        local_host = request.url.hostname in {"localhost", "127.0.0.1", "::1", "testserver"}
        if not api_key and (peer not in {"127.0.0.1", "::1", "testclient", "localhost"} or forwarded or not local_host):
            return JSONResponse({"detail": "Remote access requires server-side API authentication"}, status_code=403)
        if auth.enabled() and not api_key and not auth.local_request(request):
            return JSONResponse({"detail": "Direct account access is restricted to genuine loopback development"}, status_code=403)
        if auth.enabled():
            request.state.user = await run_in_threadpool(auth.session_user, request)
            if request.url.path not in auth.PUBLIC_PATHS:
                user = request.state.user
                if not user:
                    return JSONResponse({"detail": "Sign in required"}, status_code=401)
                readonly_post = request.method == "POST" and request.url.path in READ_ONLY_POSTS
                if user["role"] == "viewer" and request.method not in {"GET", "HEAD", "OPTIONS"} and not readonly_post:
                    return JSONResponse({"detail": "Viewer accounts cannot change procurement data"}, status_code=403)
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        allowed_origins = {v.rstrip("/") for v in os.getenv("PROCUREMENT_ALLOWED_ORIGINS", "").split(",") if v}
        same_origin = f"{request.url.scheme}://{request.url.netloc}"
        if auth.enabled() and not auth.origin_allowed(request):
            return JSONResponse({"detail": "An approved exact Origin is required for writes"}, status_code=403)
        if not auth.enabled() and origin and origin.rstrip("/") not in {same_origin, *allowed_origins}:
            return JSONResponse({"detail": "Cross-origin writes are not allowed"}, status_code=403)
        # Blocks drive-by form POSTs as well as unbounded request bodies.
        if request.headers.get("content-type", "").split(";")[0] not in {"", "application/json"}:
            return JSONResponse({"detail": "Use application/json"}, status_code=415)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_BODY_BYTES:
                return JSONResponse({"detail": "Request body exceeds 128 KiB"}, status_code=413)
        request._body = bytes(body)
    response = await call_next(request)
    if (auth.enabled() and request.state.user and is_api and request.method in auth.WRITE_METHODS
            and 200 <= response.status_code < 300 and not request.url.path.startswith("/api/v1/auth/")
            and request.url.path not in READ_ONLY_POSTS):
        # Best-effort actor metadata; never copy request bodies, notes, passwords,
        # invitation/session tokens, source URLs, or query strings into audit logs.
        try:
            await run_in_threadpool(_audit_business_write, request)
        except sqlite3.Error:
            LOGGER.error("business audit metadata unavailable")
    return response


def _audit_business_write(request: Request):
    # A busy SQLite writer must not block the ASGI event loop.
    route = request.scope.get("route")
    with database.connection(write=True) as db:
        auth.audit(db, request, "business.write", user_id=request.state.user["id"],
                   target_id=request.method + " " + getattr(route, "path", "business"))


@app.exception_handler(RequestValidationError)
async def invalid_request(request, exc):
    # FastAPI's default validation response may echo the password/token input.
    # Keep useful field locations/messages, but never echo any submitted value.
    return JSONResponse({"detail": [{key: error[key] for key in ("type", "loc", "msg") if key in error}
                                     for error in exc.errors()]}, status_code=422)


@app.exception_handler(sqlite3.IntegrityError)
async def integrity_error(request, exc):
    return JSONResponse({"detail": "Related record does not exist or violates a data constraint"}, status_code=409)


@app.exception_handler(sqlite3.OperationalError)
async def database_unavailable(request, exc):
    retryable = database.is_retryable_lock_error(exc)
    context = {
        "request_id": getattr(request.state, "request_id", "unknown"),
        "sqlite_errorcode": getattr(exc, "sqlite_errorcode", None),
        "sqlite_errorname": getattr(exc, "sqlite_errorname", None),
    }
    # Do not log request bodies, headers, cookies, query strings, or bound SQL
    # parameters. Unexpected failures retain their full server-side traceback;
    # clients receive a generic message, never database internals.
    log_message = "database operation failed: request_id=%s sqlite_errorcode=%s sqlite_errorname=%s"
    log_args = (context["request_id"], context["sqlite_errorcode"], context["sqlite_errorname"])
    if retryable:
        LOGGER.warning(log_message, *log_args, extra=context)
        return JSONResponse({"detail": "Database temporarily unavailable; retry later"}, status_code=503,
                            headers={"Retry-After": "1"})
    LOGGER.error(log_message, *log_args, extra=context, exc_info=(type(exc), exc, exc.__traceback__))
    return JSONResponse({"detail": "Internal server error"}, status_code=500)


@app.get("/api/v1/health", tags=["Service"])
def health():
    # Never exposes credentials, source URLs, file paths, or database contents.
    return {"status": "ok", "version": app.version, "engine": engine_status()}


app.include_router(assistant.router)
app.include_router(search.router)
app.include_router(sourcing.router)
app.include_router(auth.router)
app.include_router(schedule.router)
app.include_router(tracking.router)
app.include_router(followups.router)
app.include_router(email_sync.router)

# Static assets are deployed beside this process; APIs above always take priority.
CLIENT_DIST = Path(__file__).resolve().parents[2] / "client-dist"
if CLIENT_DIST.exists():
    assets = CLIENT_DIST / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def frontend(path: str):
        if path == "api" or path.startswith("api/"):
            raise HTTPException(404, "API endpoint not found")
        resolved = (CLIENT_DIST / path).resolve()
        if resolved.is_relative_to(CLIENT_DIST.resolve()) and resolved.is_file():
            return FileResponse(resolved)
        return FileResponse(CLIENT_DIST / "index.html")
