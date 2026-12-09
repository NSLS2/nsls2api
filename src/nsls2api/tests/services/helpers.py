"""Helpers shared by the sync and user lookup tests."""

from unittest.mock import AsyncMock

import httpx
import pytest

from nsls2api.models.pass_models import PassExperimenter, PassPerson, PassProposal
from nsls2api.models.proposals import Proposal, User
from nsls2api.services import graph_lookup_service, pass_service

PROPOSAL_ID = "999888"
APP_LOGGER = "uvicorn.error.nsls2api"


def pass_person(bnl_id: str | None, email: str) -> dict:
    return {
        "BNL_ID": bnl_id,
        "Email": email,
        "First_Name": "First",
        "Last_Name": "Last",
    }


def stored_user(bnl_id: str | None, email: str, username: str | None) -> User:
    return User(bnl_id=bnl_id, email=email, username=username)


async def store_proposal(users: list[User]) -> None:
    await Proposal(
        proposal_id=PROPOSAL_ID,
        data_session=f"pass-{PROPOSAL_ID}",
        users=users,
    ).insert()


def mock_pass(monkeypatch, experimenters: list[dict], pi: dict | None) -> None:
    proposal = PassProposal(
        Proposal_ID=int(PROPOSAL_ID),
        Proposal_Type_ID=123,
        Title="Test proposal",
        Experimenters=[PassExperimenter(**person) for person in experimenters],
        PI=PassPerson(**pi) if pi else None,
    )
    monkeypatch.setattr(pass_service, "get_proposal", AsyncMock(return_value=proposal))
    monkeypatch.setattr(
        pass_service, "get_saf_from_proposal", AsyncMock(return_value=[])
    )


LIFE_NUMBER = "50001"


# A fake nsls2api-graph-lookup service


def use_graph_service(monkeypatch, handler) -> list[httpx.Request]:
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    monkeypatch.setattr(
        graph_lookup_service,
        "_make_transport",
        lambda socket_path: httpx.MockTransport(record),
    )
    return requests


def answer(status: int, body=None, content: bytes | None = None):
    if content is not None:
        return lambda request: httpx.Response(status, content=content)
    return lambda request: httpx.Response(status, json=body)


def fail_with(error: Exception):
    def handler(request):
        raise error

    return handler


FAULTS = [
    pytest.param(answer(503, {"error": "lookup_failed", "reason": reason}), id=reason)
    for reason in (
        "token",
        "graph_unreachable",
        "graph_error",
        "ambiguous",
        "bad_response",
        "too_many_results",
        "internal",
    )
] + [
    pytest.param(answer(422, {"detail": "malformed"}), id="422"),
    pytest.param(answer(500, {"error": "boom"}), id="500"),
    pytest.param(answer(404, {"detail": "Not Found"}), id="404-unknown-route"),
    pytest.param(answer(200, {"username": None}), id="200-no-username"),
    pytest.param(answer(200, {"username": ""}), id="200-empty-username"),
    pytest.param(answer(200, content=b"not json"), id="200-not-json"),
    pytest.param(fail_with(httpx.ConnectError("refused")), id="connect-error"),
    pytest.param(fail_with(httpx.ReadTimeout("timeout")), id="timeout"),
    pytest.param(fail_with(RuntimeError("unexpected")), id="unexpected-error"),
]
