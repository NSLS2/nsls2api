"""Exercise the Slack client's HTTP contract against the real app and database."""

import anyio
import httpx
import pytest
from httpx import ASGITransport
from nsls2api_slack import cli

from nsls2api.main import app
from nsls2api.models.beamlines import Beamline
from nsls2api.models.cycles import Cycle
from nsls2api.models.proposal_types import ProposalType
from nsls2api.models.proposals import Proposal, User
from nsls2api.models.slack_models import SlackChannel

CONFIG = cli.Config("nsls2", frozenset({"ZZZ"}))


class AppTransport(httpx.BaseTransport):
    """Forward worker-thread requests onto the database fixture's event loop."""

    def __init__(self):
        self.inner = ASGITransport(app=app)
        self.requests = []

    def handle_request(self, request):
        self.requests.append(request)
        copy = httpx.Request(
            request.method, request.url, headers=request.headers, content=request.read()
        )
        return anyio.from_thread.run(self._send, copy)

    async def _send(self, request):
        response = await self.inner.handle_async_request(request)
        try:
            content = await response.aread()
            return httpx.Response(
                response.status_code, headers=response.headers, content=content
            )
        finally:
            await response.aclose()


class FakeSlack:
    """Only the Slack calls this contract needs; unexpected methods fail."""

    def __init__(self):
        self.calls = []

    def conversations_create(self, **kwargs):
        self.calls.append(("conversations_create", kwargs))
        return {
            "ok": True,
            "channel": {"id": f"C_{kwargs['name']}", "is_private": True},
        }

    def conversations_info(self, **kwargs):
        self.calls.append(("conversations_info", kwargs))
        return {
            "ok": True,
            "channel": {
                "id": kwargs["channel"],
                "is_private": True,
                "is_member": True,
            },
        }

    def conversations_members(self, **kwargs):
        self.calls.append(("conversations_members", kwargs))
        return {"ok": True, "members": []}

    def users_lookupByEmail(self, **kwargs):
        self.calls.append(("users_lookupByEmail", kwargs))
        return {"ok": True, "user": {"id": "U_MEMBER"}}

    def conversations_setTopic(self, **kwargs):
        self.calls.append(("conversations_setTopic", kwargs))
        return {"ok": True}

    def conversations_invite(self, **kwargs):
        self.calls.append(("conversations_invite", kwargs))
        return {"ok": True}


@pytest.fixture
async def api(admin_api_key):
    beamline = await Beamline.find_one(Beamline.name == "ZZZ")
    beamline.slack_channel_managers = ["U_MANAGER"]
    beamline.slack_beamline_bot_user_id = "U_BOT"
    await beamline.save()
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    proposal.users = [User(email="member@example.org")]
    await proposal.save()
    transport = AppTransport()
    with httpx.Client(transport=transport) as client:
        yield cli.Nsls2Api("http://test", admin_api_key["key"], client)
    await transport.inner.aclose()


@pytest.mark.anyio
async def test_proposal_ids_from_cycle_and_commissioning(api):
    cycle = await Cycle.find_one(Cycle.name == "1999-1")
    cycle.proposals = ["314159", "300001"]
    await cycle.save()
    await ProposalType(
        code="C", facility_id="nsls2", description="Commissioning", pass_id="300005"
    ).insert()
    for proposal_id in ("300001", "300002"):
        await Proposal(
            proposal_id=proposal_id,
            data_session=f"pass-{proposal_id}",
            pass_type_id="300005",
            instruments=["ZZZ"],
        ).insert()

    assert await anyio.to_thread.run_sync(api.proposal_ids, "nsls2") == [
        "314159",
        "300001",
        "300002",
    ]


@pytest.mark.anyio
async def test_dry_run_selects_channels_without_writes(api):
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    before = proposal.model_dump()
    spec = await anyio.to_thread.run_sync(api.channel_spec, "314159")
    plans = cli.select_channels(spec, frozenset({"ZZZ"}))
    assert [p.name for p in plans] == ["pass-314159", "pass-314159-zzz"]
    assert [p.topic for p in plans] == [
        "Discussion channel for proposal 314159 - PI: Unknown Unknown - Title: Test Proposal",
        "ZZZ Beamline notifications for proposal 314159 - PI: Unknown Unknown - Title: Test Proposal",
    ]
    assert plans[1].member_ids == ("U_MANAGER", "U_BOT")
    assert plans[0].emails == ("member@example.org",)
    assert await anyio.to_thread.run_sync(
        cli.process_proposal, "314159", api, None, CONFIG
    )
    assert (await Proposal.get(proposal.id)).model_dump() == before
    assert all(r.method == "GET" for r in api.client._transport.requests)


@pytest.mark.anyio
async def test_apply_registers_created_channels(api):
    slack = FakeSlack()
    assert await anyio.to_thread.run_sync(
        cli.process_proposal, "314159", api, cli.SlackOps(slack), CONFIG
    )
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    stored = {c.channel_name: c.channel_id for c in proposal.slack_channels}
    assert stored == {
        "pass-314159": "C_pass-314159",
        "pass-314159-zzz": "C_pass-314159-zzz",
    }
    spec = await anyio.to_thread.run_sync(api.channel_spec, "314159")
    assert [c["channel_id"] for c in spec] == [
        "C_pass-314159",
        "C_pass-314159-zzz",
    ]
    topics = [
        args for method, args in slack.calls if method == "conversations_setTopic"
    ]
    assert topics == [
        {
            "channel": "C_pass-314159",
            "topic": "Discussion channel for proposal 314159 - PI: Unknown Unknown - Title: Test Proposal",
        },
        {
            "channel": "C_pass-314159-zzz",
            "topic": "ZZZ Beamline notifications for proposal 314159 - PI: Unknown Unknown - Title: Test Proposal",
        },
    ]
    invites = [args for method, args in slack.calls if method == "conversations_invite"]
    assert len(invites) == 2
    assert all(
        args["users"] == ["U_MANAGER", "U_BOT", "U_MEMBER"] and args["force"]
        for args in invites
    )


@pytest.mark.anyio
async def test_stored_id_kept_on_rerun(api):
    proposal = await Proposal.find_one(Proposal.proposal_id == "314159")
    proposal.slack_channels = [
        SlackChannel(channel_name="pass-314159", channel_id="C_EXISTING")
    ]
    await proposal.save()
    slack = FakeSlack()
    assert await anyio.to_thread.run_sync(
        cli.process_proposal, "314159", api, cli.SlackOps(slack), CONFIG
    )
    assert [a["name"] for m, a in slack.calls if m == "conversations_create"] == [
        "pass-314159-zzz"
    ]
    proposal = await Proposal.get(proposal.id)
    stored = {c.channel_name: c.channel_id for c in proposal.slack_channels}
    assert stored == {
        "pass-314159": "C_EXISTING",
        "pass-314159-zzz": "C_pass-314159-zzz",
    }


@pytest.mark.anyio
async def test_unenabled_beamline_selects_nothing(api):
    slack = FakeSlack()
    other = cli.Config("nsls2", frozenset({"OTHER"}))
    assert await anyio.to_thread.run_sync(
        cli.process_proposal, "314159", api, cli.SlackOps(slack), other
    )
    assert slack.calls == []
    assert (
        await Proposal.find_one(Proposal.proposal_id == "314159")
    ).slack_channels == []
