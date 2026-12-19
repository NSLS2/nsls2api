"""Client for the nsls2api-graph-lookup service, which answers over a local unix socket.

Only a 404 with ``{"error": "not_found"}`` means "not found". Every other answer,
and any error reaching the service, is FAILED so that the caller keeps what it has
stored. Nothing here logs an identifier; logs carry only the kind and the reason.
"""

import asyncio
from urllib.parse import quote

import httpx

from nsls2api.infrastructure.config import get_settings
from nsls2api.infrastructure.logging import logger
from nsls2api.models.user_lookup import (
    UsernameLookupResult,
    UsernameLookupStatus,
    normalize_lookup_id,
)

# Requests go over the unix socket; this host name is never resolved.
BASE_URL = "http://graph-lookup"

_semaphore: asyncio.Semaphore | None = None
_semaphore_loop: asyncio.AbstractEventLoop | None = None


def _make_transport(socket_path: str) -> httpx.AsyncBaseTransport:
    return httpx.AsyncHTTPTransport(uds=socket_path)


def _get_semaphore() -> asyncio.Semaphore:
    global _semaphore, _semaphore_loop
    loop = asyncio.get_running_loop()
    if _semaphore is None or _semaphore_loop is not loop:
        _semaphore = asyncio.Semaphore(get_settings().graph_lookup_max_concurrency)
        _semaphore_loop = loop
    return _semaphore


# The reasons the service sends with a 503 (see nsls2api-graph-lookup/README.md).
# Only these are passed on: the reason comes from the response, and anything else
# could hold an identifier, which must not reach a log or a count.
SERVICE_FAILURE_REASONS = frozenset(
    {
        "token",
        "graph_unreachable",
        "graph_error",
        "graph_throttled",
        "ambiguous",
        "no_personal_account",
        "bad_response",
        "too_many_results",
        "internal",
    }
)


def _service_reason(body: dict) -> str:
    reason = body.get("reason")
    if reason is None:
        return "unknown"
    if isinstance(reason, str) and reason in SERVICE_FAILURE_REASONS:
        return reason
    return "unrecognized_reason"


def _failed(kind: str, reason: str) -> UsernameLookupResult:
    logger.warning(f"Graph lookup failed: kind={kind} reason={reason}")
    return UsernameLookupResult(UsernameLookupStatus.FAILED, reason=reason)


def _result_from_response(kind: str, response: httpx.Response) -> UsernameLookupResult:
    try:
        body = response.json()
    except ValueError:
        body = None

    if response.status_code == 200:
        username = body.get("username") if isinstance(body, dict) else None
        if isinstance(username, str) and username.strip():
            enabled = body.get("account_enabled")
            return UsernameLookupResult(
                UsernameLookupStatus.FOUND,
                username,
                enabled if isinstance(enabled, bool) else None,
            )
        return _failed(kind, "bad_response")

    # A 404 from anything other than the lookup itself (an unknown route, for
    # example) is not an answer about the person. The exact body is the service's
    # error(404, "not_found") in nsls2api-graph-lookup/.../app.py: keep in step.
    if response.status_code == 404 and body == {"error": "not_found"}:
        return UsernameLookupResult(UsernameLookupStatus.NOT_FOUND)

    if response.status_code == 503 and isinstance(body, dict):
        return _failed(kind, _service_reason(body))

    if response.status_code == 422:
        logger.error(f"Graph lookup rejected a malformed identifier: kind={kind}")
        return UsernameLookupResult(UsernameLookupStatus.FAILED, reason="malformed_id")

    return _failed(kind, f"http_{response.status_code}")


async def get_username_by_id(life_number: str | None) -> UsernameLookupResult:
    """Look up the username for a life number through the Graph lookup service.

    Returns FOUND with the username, NOT_FOUND only when the service says that
    Graph has no matching account, and FAILED for anything else. Empty IDs and
    the placeholders TBD and IDK are NOT_FOUND without calling the service.
    """
    kind = "life_number"
    life_number = normalize_lookup_id(life_number)
    if life_number is None:
        return UsernameLookupResult(UsernameLookupStatus.NOT_FOUND)

    settings = get_settings()
    path = f"/v1/users/by-life-number/{quote(life_number, safe='')}"
    try:
        # One limit for the whole lookup: the wait for a free slot and the request.
        # httpx's own timeouts apply to each connect and each read, not to the total.
        # No retries: the service already retries transient Graph faults.
        async with (
            asyncio.timeout(settings.graph_lookup_timeout),
            _get_semaphore(),
            httpx.AsyncClient(
                base_url=BASE_URL,
                transport=_make_transport(settings.graph_lookup_socket),
                timeout=httpx.Timeout(settings.graph_lookup_timeout, connect=5.0),
            ) as client,
        ):
            response = await client.get(path)
    except Exception as error:  # noqa: BLE001 - whatever it is, the answer is "unknown"
        # Only the type is kept: the message can hold the URL, and so the identifier.
        return _failed(kind, type(error).__name__)

    return _result_from_response(kind, response)
