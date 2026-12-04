"""The HTTP interface: lookups by life number, username and e-mail, plus health.

Answers: 200 with the user, 404 when Graph answered and no account matches, 503 when
there is no usable answer, 422 for a malformed identifier. A caller must treat 503 as
"unknown" and never as "not found".
"""

import logging
import ssl
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import Annotated

import httpx2
from fastapi import FastAPI, Path
from fastapi.responses import JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST

from nsls2api_graph_lookup.auth import MsalTokenProvider
from nsls2api_graph_lookup.config import Settings, get_settings
from nsls2api_graph_lookup.credentials import load_credentials
from nsls2api_graph_lookup.graph import GraphClient, LookupFailed
from nsls2api_graph_lookup.logs import flush_logs
from nsls2api_graph_lookup.metrics import Metrics
from nsls2api_graph_lookup.models import User

log = logging.getLogger(__name__)

ID_PATTERN = r"^[A-Za-z0-9._-]{1,64}$"
EMAIL_PATTERN = r"^[^\s@/\\]{1,128}@[^\s@/\\]{1,128}$"

LifeNumber = Annotated[
    str, Path(pattern=ID_PATTERN, description="Life number (employeeId)")
]
Username = Annotated[str, Path(pattern=ID_PATTERN, description="Account name")]
Email = Annotated[
    str, Path(pattern=EMAIL_PATTERN, max_length=254, description="E-mail address")
]

ERRORS = {
    404: {"description": "Graph answered and no account matches."},
    503: {"description": "No usable answer from Graph. Not the same as not found."},
}


def build_graph_client(settings: Settings, metrics: Metrics) -> GraphClient:
    """Fails at start-up, with a clear message, if the key or certificate is unusable."""
    credentials = load_credentials(settings.key_file, settings.certificate_file)
    tokens = MsalTokenProvider(settings, credentials)
    # httpx2 uses the operating system's trust store unless it is given a context.
    verify = (
        ssl.create_default_context(cafile=str(settings.ca_bundle))
        if settings.ca_bundle
        else True
    )
    http = httpx2.AsyncClient(
        verify=verify,
        limits=httpx2.Limits(max_connections=settings.max_concurrency),
    )
    return GraphClient(
        http,
        tokens,
        graph_url=settings.graph_url,
        preferred_ou=settings.preferred_ou,
        timeout=settings.request_timeout,
        max_retries=settings.max_retries,
        max_retry_wait=settings.max_retry_wait,
        max_concurrency=settings.max_concurrency,
        metrics=metrics,
    )


def create_app(
    settings: Settings | None = None,
    *,
    graph: GraphClient | None = None,
    metrics: Metrics | None = None,
) -> FastAPI:
    metrics = metrics or Metrics()
    if graph is None:
        graph = build_graph_client(settings or get_settings(), metrics)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await graph.aclose()
        metrics.shutdown()
        flush_logs()

    # No /docs or /redoc (they load scripts from a CDN); /openapi.json is the contract.
    app = FastAPI(
        title="nsls2api-graph-lookup",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
    )

    def error(status: int, code: str, reason: str | None = None) -> JSONResponse:
        body = {"error": code} | ({"reason": reason} if reason else {})
        return JSONResponse(body, status_code=status)

    def failed(kind: str, reason: str) -> JSONResponse:
        metrics.lookup(kind, "failed")
        metrics.failure(reason)
        if reason != "internal":
            log.warning("lookup failed: kind=%s reason=%s", kind, reason)
        return error(503, "lookup_failed", reason)

    async def answer(kind: str, lookup: Awaitable[User | None]) -> User | JSONResponse:
        # Nothing identifying is logged or kept: not the identifier, not the account.
        try:
            user = await lookup
        except LookupFailed as exc:
            return failed(kind, exc.reason)
        except Exception as exc:  # noqa: BLE001 - whatever it is, the answer is "unknown"
            # Only the exception type is logged: its message, and a traceback, can hold
            # the URL of the request, and so the identifier that was looked up.
            log.error(
                "unexpected error in a lookup: kind=%s type=%s",
                kind,
                type(exc).__name__,
            )
            return failed(kind, "internal")
        if user is None:
            metrics.lookup(kind, "not_found")
            return error(404, "not_found")
        metrics.lookup(kind, "found")
        return user

    @app.get(
        "/v1/users/by-life-number/{life_number}", response_model=User, responses=ERRORS
    )
    async def by_life_number(life_number: LifeNumber):
        return await answer("life_number", graph.by_life_number(life_number))

    @app.get("/v1/users/by-username/{username}", response_model=User, responses=ERRORS)
    async def by_username(username: Username):
        return await answer("username", graph.by_username(username))

    @app.get("/v1/users/by-email/{email}", response_model=User, responses=ERRORS)
    async def by_email(email: Email):
        return await answer("email", graph.by_email(email))

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        if await graph.ready():
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "not_ready", "reason": "token"}, status_code=503)

    @app.get("/metrics")
    async def prometheus_metrics() -> PlainTextResponse:
        return PlainTextResponse(
            metrics.render().decode(), media_type=CONTENT_TYPE_LATEST
        )

    return app
