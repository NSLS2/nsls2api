import ast
import asyncio
import logging
from pathlib import Path

import httpx
import pytest

from nsls2api.infrastructure.config import get_settings
from nsls2api.models.user_lookup import UsernameLookupResult, UsernameLookupStatus
from nsls2api.services import graph_lookup_service
from nsls2api.tests.services.helpers import (
    APP_LOGGER,
    FAULTS,
    LIFE_NUMBER,
    answer,
    fail_with,
    use_graph_service,
)

FOUND = UsernameLookupStatus.FOUND
NOT_FOUND = UsernameLookupStatus.NOT_FOUND
FAILED = UsernameLookupStatus.FAILED

SERVICE_SOURCE = (
    Path(__file__).resolve().parents[4]
    / "nsls2api-graph-lookup"
    / "src"
    / "nsls2api_graph_lookup"
)


def _strings_in_calls(path: Path, function: str, argument: int) -> set[str]:
    """Every string that can reach argument `argument` of calls to `function`."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", None) == function
            and len(node.args) > argument
        ):
            found |= {
                n.value
                for n in ast.walk(node.args[argument])
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
            }
    return found


@pytest.mark.skipif(
    not SERVICE_SOURCE.is_dir(), reason="the service's source is not here"
)
def test_reasons_match_what_the_service_can_send():
    """The client passes on exactly the reasons the service's code can send.

    A reason added to the service and not here would be reported as
    unrecognized_reason, which hides why lookups fail.
    """
    service_reasons = _strings_in_calls(
        SERVICE_SOURCE / "graph.py", "LookupFailed", 0
    ) | _strings_in_calls(SERVICE_SOURCE / "app.py", "failed", 1)

    assert service_reasons == graph_lookup_service.SERVICE_FAILURE_REASONS


@pytest.mark.anyio
async def test_found(monkeypatch):
    requests = use_graph_service(
        monkeypatch,
        answer(200, {"username": "alice", "life_number": LIFE_NUMBER, "email": None}),
    )

    result = await graph_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert result == UsernameLookupResult(FOUND, "alice")
    assert [r.url.path for r in requests] == [f"/v1/users/by-life-number/{LIFE_NUMBER}"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("account_enabled", "expected"),
    [(True, True), (False, False), (None, None), ("yes", None)],
)
async def test_found_keeps_account_enabled(monkeypatch, account_enabled, expected):
    use_graph_service(
        monkeypatch,
        answer(200, {"username": "alice", "account_enabled": account_enabled}),
    )

    result = await graph_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert result == UsernameLookupResult(FOUND, "alice", expected)


@pytest.mark.anyio
async def test_only_the_service_not_found_answer_is_not_found(monkeypatch):
    use_graph_service(monkeypatch, answer(404, {"error": "not_found"}))

    result = await graph_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert result == UsernameLookupResult(NOT_FOUND)


@pytest.mark.anyio
@pytest.mark.parametrize("handler", FAULTS)
async def test_every_fault_is_failed_and_logs_no_identifier(
    monkeypatch, caplog, handler
):
    use_graph_service(monkeypatch, handler)

    with caplog.at_level(logging.DEBUG, logger=APP_LOGGER):
        result = await graph_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert result.status == FAILED
    assert result.username is None
    assert result.reason
    assert LIFE_NUMBER not in result.reason
    assert caplog.records
    assert all(LIFE_NUMBER not in r.getMessage() for r in caplog.records)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        (answer(503, {"error": "lookup_failed", "reason": "ambiguous"}), "ambiguous"),
        (
            answer(503, {"error": "lookup_failed", "reason": "graph_throttled"}),
            "graph_throttled",
        ),
        (answer(503, {"error": "lookup_failed"}), "unknown"),
        (answer(422, {"detail": "malformed"}), "malformed_id"),
        (answer(500, {"error": "boom"}), "http_500"),
        (answer(404, {"detail": "Not Found"}), "http_404"),
        (answer(200, {"username": None}), "bad_response"),
        (fail_with(httpx.ConnectError("refused")), "ConnectError"),
    ],
)
async def test_failure_reason(monkeypatch, handler, reason):
    use_graph_service(monkeypatch, handler)

    result = await graph_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert result == UsernameLookupResult(FAILED, reason=reason)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "reason",
    [
        {"life_number": LIFE_NUMBER},
        f"no account for {LIFE_NUMBER}",
        [LIFE_NUMBER],
        "rate_limited",
        "",
    ],
)
async def test_unexpected_503_reason_is_replaced_and_never_logged(
    monkeypatch, caplog, reason
):
    use_graph_service(
        monkeypatch, answer(503, {"error": "lookup_failed", "reason": reason})
    )

    with caplog.at_level(logging.DEBUG):
        result = await graph_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert result == UsernameLookupResult(FAILED, reason="unrecognized_reason")
    assert all(LIFE_NUMBER not in r.getMessage() for r in caplog.records)


@pytest.mark.anyio
async def test_no_identifier_in_any_log_with_root_logging_turned_up(
    monkeypatch, caplog
):
    use_graph_service(monkeypatch, answer(200, {"username": "alice"}))

    with caplog.at_level(logging.DEBUG):
        await graph_lookup_service.get_username_by_id(LIFE_NUMBER)
    assert all(LIFE_NUMBER not in r.getMessage() for r in caplog.records)

    # The check above would catch a leak: without the pinned level, httpx logs
    # the request line, and so the life number.
    caplog.clear()
    monkeypatch.setattr(logging.getLogger("httpx"), "level", logging.NOTSET)
    with caplog.at_level(logging.DEBUG):
        await graph_lookup_service.get_username_by_id(LIFE_NUMBER)
    assert any(LIFE_NUMBER in r.getMessage() for r in caplog.records)


@pytest.mark.anyio
async def test_timeout_covers_a_slow_response(monkeypatch):
    monkeypatch.setattr(get_settings(), "graph_lookup_timeout", 0.05)

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={"username": "alice"})

    use_graph_service(monkeypatch, slow)

    result = await graph_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert result == UsernameLookupResult(FAILED, reason="TimeoutError")


@pytest.mark.anyio
async def test_timeout_covers_the_wait_for_a_free_slot(monkeypatch):
    monkeypatch.setattr(get_settings(), "graph_lookup_timeout", 0.05)
    monkeypatch.setattr(
        graph_lookup_service, "_get_semaphore", lambda: asyncio.Semaphore(0)
    )
    requests = use_graph_service(monkeypatch, answer(200, {"username": "alice"}))

    result = await graph_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert result == UsernameLookupResult(FAILED, reason="TimeoutError")
    assert requests == []


@pytest.mark.anyio
async def test_missing_socket_is_failed(monkeypatch, tmp_path):
    monkeypatch.setattr(
        get_settings(), "graph_lookup_socket", str(tmp_path / "missing.sock")
    )

    result = await graph_lookup_service.get_username_by_id(LIFE_NUMBER)

    assert result.status == FAILED
    assert result.reason


@pytest.mark.anyio
async def test_id_is_stripped_before_the_request(monkeypatch):
    requests = use_graph_service(monkeypatch, answer(200, {"username": "alice"}))

    result = await graph_lookup_service.get_username_by_id(f"  {LIFE_NUMBER} ")

    assert result.status == FOUND
    assert [r.url.path for r in requests] == [f"/v1/users/by-life-number/{LIFE_NUMBER}"]


@pytest.mark.anyio
@pytest.mark.parametrize("life_number", [None, "", "TBD", "idk"])
async def test_placeholder_is_not_looked_up(monkeypatch, life_number):
    requests = use_graph_service(monkeypatch, answer(200, {"username": "alice"}))

    result = await graph_lookup_service.get_username_by_id(life_number)

    assert result == UsernameLookupResult(NOT_FOUND)
    assert requests == []
