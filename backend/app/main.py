import asyncio
import logging
import math
import shutil
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import get_settings
from sqlalchemy import text

from app.models.database import engine, init_db, run_data_migrations
from app.auth.oauth import router as auth_router, setup_oauth
from app.api.maps import router as maps_router
from app.api.nodes import router as nodes_router
from app.api.links import router as links_router
from app.api.datasources import router as datasources_router
from app.api.public import router as public_router
from app.datasources import observium

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s"
)
logger = logging.getLogger("netmap")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    await run_data_migrations()
    yield
    await observium.close_pool()


app = FastAPI(
    title="Netmap NG",
    description="Modern network weathermap with Observium integration",
    version="0.1.0",
    lifespan=lifespan,
    # Disable docs in production (can be re-enabled with env var)
    docs_url="/docs" if get_settings().auth_disabled else None,
    redoc_url=None,
)

settings = get_settings()

# Middleware
is_https = settings.app_base_url.startswith("https://")
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.app_secret_key,
    https_only=is_https,
    same_site="lax",
    max_age=86400,  # 24h
)

cors_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)


def _origin(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


trusted_origins = {_origin(origin) for origin in cors_origins}
trusted_origins.add(_origin(settings.app_base_url))
trusted_origins.discard("")


# Map writes are far smaller than 1 MiB; the cap stops a client from storing
# huge JSON blobs (extra, style, scales...) that every viewer then downloads.
MAX_BODY_BYTES = 1024 * 1024


class _BodyTooLarge(StarletteHTTPException):
    # An HTTPException, so FastAPI's body parsing re-raises it as a 413
    # instead of turning it into a generic 400.
    def __init__(self) -> None:
        super().__init__(status_code=413, detail="Request too large")


class BodyLimitMiddleware:
    """Reject bodies over MAX_BODY_BYTES, counting the bytes actually received
    (a Content-Length can be absent with chunked encoding, or understated)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        too_large = JSONResponse(
            status_code=413, content={"detail": "Request too large"}
        )
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                if not value.isdigit() or int(value) > MAX_BODY_BYTES:
                    await too_large(scope, receive, send)
                    return
        received = 0
        started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_BODY_BYTES:
                    raise _BodyTooLarge
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except _BodyTooLarge:
            if not started:
                await too_large(scope, receive, send)


app.add_middleware(BodyLimitMiddleware)


@app.middleware("http")
async def enforce_trusted_origin(request: Request, call_next):
    """Reject cross-origin writes that could ride an authenticated session."""
    if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
        origin = request.headers.get("origin")
        if origin and _origin(origin) not in trusted_origins:
            return JSONResponse(
                status_code=403,
                content={"detail": "Untrusted request origin"},
            )
    return await call_next(request)


# Security headers middleware
@app.middleware("http")
async def security_headers(request: Request, call_next):
    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if is_https:
        response.headers["Strict-Transport-Security"] = (
            "max-age=31536000; includeSubDomains"
        )
    return response


# Audit logging middleware
@app.middleware("http")
async def audit_log(request: Request, call_next):
    # Log write operations, failed ones included: an exception escaping the
    # handler is logged as 500 (what the client gets). A cancelled request
    # (client gone) is not logged as a failure.
    status: int | None = None
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    except Exception:
        status = 500
        raise
    finally:
        if status is not None and request.method in ("POST", "PUT", "PATCH", "DELETE"):
            session = request.scope.get("session", {})
            user = session.get("user", {})
            email = user.get("email", "anonymous")
            logger.info(
                "AUDIT %s %s %s -> %s",
                email,
                request.method,
                request.url.path,
                status,
            )


def _json_safe(value: Any) -> Any:
    """Replace NaN/Infinity (not valid JSON) by their string form."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    return value


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    """FastAPI's default 422, but a NaN in the rejected input (json.loads
    accepts a bare NaN) no longer turns the 422 into a 500."""
    return JSONResponse(
        status_code=422,
        content={"detail": _json_safe(jsonable_encoder(exc.errors()))},
    )


# OAuth setup
setup_oauth(settings)

# Routes
app.include_router(auth_router)
app.include_router(maps_router)
app.include_router(nodes_router)
app.include_router(links_router)
app.include_router(datasources_router)
app.include_router(public_router)


@app.get("/health")
async def health():
    """Liveness: the process answers."""
    return {"status": "ok"}


READY_OBSERVIUM_TIMEOUT_SECONDS = 2.0


async def _observium_ready() -> str:
    """ "ok" or "unavailable"; never raises, never waits more than 2 s."""
    try:
        async with asyncio.timeout(READY_OBSERVIUM_TIMEOUT_SECONDS):
            async with observium.get_observium_db() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT 1")
                    await cur.fetchone()
    except Exception:
        # Already logged once per outage by the Observium layer.
        return "unavailable"
    return "ok"


@app.get("/health/ready")
async def health_ready():
    """Readiness: 503 only if the app's own database is unusable.

    Observium and rrdtool are reported, not required: without them maps still
    load (traffic shows as unavailable). No hostnames or error texts exposed.
    """
    sqlite_ok = True
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as exc:
        sqlite_ok = False
        logger.warning("Readiness: app database check failed (%s)", type(exc).__name__)
    body = {
        "status": "ok" if sqlite_ok else "error",
        "sqlite": "ok" if sqlite_ok else "error",
        "rrdtool": shutil.which("rrdtool") is not None,
        "observium": await _observium_ready(),
    }
    return JSONResponse(body, status_code=200 if sqlite_ok else 503)
