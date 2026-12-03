import json
import time
from typing import Any

import httpx
import pytest
from nsls2api_slack import cli as job
from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse


def entry(name="pass-1", beamlines=None, stored_id=None, topic="T", bot="U2"):
    beamlines = ["BMM"] if beamlines is None else beamlines
    return {
        "channel_name": name,
        "channel_id": stored_id,
        "topic": topic,
        "beamlines": beamlines,
        "beamline_members": {
            b: {
                "slack_channel_managers": ["U1", "U1"],
                "slack_beamline_bot_user_id": bot,
            }
            for b in beamlines
        },
        "user_emails": ["member@example.org"],
    }


def test_parse_beamlines_uppercased(monkeypatch):
    seen = []
    monkeypatch.setattr(
        job,
        "process_proposal",
        lambda pid, api, slack, config: seen.append(config) or True,
    )
    monkeypatch.setattr(job, "Nsls2Api", lambda *args: object())
    assert job.main(["--beamline", "bmm", "--proposal", "1"], ENV) == 0
    assert seen == [job.Config("nsls2", frozenset({"BMM"}))]


def test_no_beamline_makes_no_requests(monkeypatch, caplog):
    monkeypatch.setattr(
        job.httpx, "Client", lambda *a, **k: pytest.fail("HTTP client created")
    )
    assert job.main(["--proposal", "1", "--apply"], ENV) == 0
    assert "no beamlines enabled" in caplog.text.lower()


def test_unknown_facility_rejected():
    with pytest.raises(SystemExit):
        job.main(["--facility", "xyz", "--beamline", "BMM"], ENV)


def test_select_channels_none_enabled():
    assert job.select_channels([entry(beamlines=["ZZZ"])], frozenset({"BMM"})) == []


def test_select_channels_filters_beamline_channels():
    general = entry(beamlines=["BMM", "ZZZ"])
    general["beamline_members"]["ZZZ"]["slack_channel_managers"] = ["U_OTHER"]
    plans = job.select_channels(
        [general, entry("pass-1-bmm"), entry("pass-1-zzz", ["ZZZ"])], frozenset({"BMM"})
    )
    assert [p.name for p in plans] == ["pass-1", "pass-1-bmm"]
    assert plans[0].member_ids == ("U1", "U2")


def test_select_channels_dedupes_and_skips_null_bot():
    assert job.select_channels([entry(bot=None)], frozenset({"BMM"}))[0].member_ids == (
        "U1",
    )


def test_select_channels_truncates_topic():
    assert (
        job.select_channels([entry(topic="x" * 300)], frozenset({"BMM"}))[0].topic
        == "x" * 250
    )


def test_select_channels_keeps_stored_id():
    assert (
        job.select_channels([entry(stored_id="C1")], frozenset({"BMM"}))[0].stored_id
        == "C1"
    )


ENV = {
    "NSLS2API_URL": "https://api-dev.nsls2.bnl.gov",
    "NSLS2API_KEY": "test-api-key",
    "SLACK_BOT_TOKEN": "test-bot-token",
}
CONFIG = job.Config("nsls2", frozenset({"BMM"}))


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: None)


def slack_error(code, status=200, headers=None):
    response = SlackResponse(
        client=None,
        http_verb="POST",
        api_url="https://slack.com/api/test",
        req_args={},
        data={"ok": False, "error": code},
        headers=headers or {},
        status_code=status,
    )
    return SlackApiError("synthetic Slack failure", response)


class FakeSlack:
    def __init__(self, **responses):
        self.responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __getattr__(self, method):
        def call(**kwargs):
            self.calls.append((method, kwargs))
            defaults = {
                "conversations_create": {
                    "channel": {"id": "C9", "name": "pass-1", "is_private": True}
                },
                "conversations_info": {
                    "channel": {"id": "C1", "is_private": True, "is_member": True}
                },
                "conversations_list": {
                    "channels": [],
                    "response_metadata": {"next_cursor": ""},
                },
                "conversations_members": {"members": ["U3"]},
                "users_lookupByEmail": {"user": {"id": "U3"}},
            }
            result = self.responses.get(method, defaults.get(method, {"ok": True}))
            if isinstance(result, list):
                result = result.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        return call


def api_for(spec, writes):
    def handler(request):
        if request.method == "PUT":
            writes.append(json.loads(request.content))
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=spec)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return job.Nsls2Api(ENV["NSLS2API_URL"], ENV["NSLS2API_KEY"], client)


def test_missing_setting_names_variable():
    with pytest.raises(SystemExit, match="NSLS2API_KEY") as error:
        job.load_settings({k: v for k, v in ENV.items() if k != "NSLS2API_KEY"})
    assert "test-bot-token" not in str(error.value)


def test_proposal_ids_merges_cycle_and_commissioning():
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("cycles/current"):
            return httpx.Response(200, json={"cycle": "2026-3"})
        if request.url.path.endswith("commissioning"):
            assert request.url.params["facility"] == "nsls2"
            return httpx.Response(200, json={"commissioning_proposals": ["2", "3"]})
        assert request.url.path == "/v1/facility/nsls2/cycle/2026-3/proposals"
        return httpx.Response(200, json={"proposals": ["1", "2"]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        api = job.Nsls2Api(ENV["NSLS2API_URL"], ENV["NSLS2API_KEY"], client)
        assert api.proposal_ids("nsls2") == ["1", "2", "3"]
    assert all(r.headers["Authorization"] == "test-api-key" for r in requests)


@pytest.mark.parametrize("status,expected", [(503, 2), (404, 1)])
def test_api_retries_only_transient_failure(status, expected):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(status if len(calls) == 1 else 200, json=[])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        api = job.Nsls2Api(ENV["NSLS2API_URL"], ENV["NSLS2API_KEY"], client)
        if status == 404:
            with pytest.raises(httpx.HTTPStatusError):
                api.channel_spec("1")
        else:
            assert api.channel_spec("1") == []
    assert len(calls) == expected


def test_dry_run_makes_no_writes(monkeypatch):
    writes = []
    api = api_for([entry()], writes)
    monkeypatch.setattr(job, "Nsls2Api", lambda *args: api)
    monkeypatch.setattr(
        job,
        "WebClient",
        lambda *args, **kwargs: pytest.fail("dry run constructed Slack client"),
    )
    assert job.main(["--beamline", "BMM", "--proposal", "1"], ENV) == 0
    assert writes == []


def test_creates_channel_invites_and_registers():
    writes = []
    slack = FakeSlack()
    assert job.process_proposal(
        "1", api_for([entry()], writes), job.SlackOps(slack), CONFIG
    )
    assert writes == [[{"channel_name": "pass-1", "channel_id": "C9"}]]
    assert ("conversations_setTopic", {"channel": "C9", "topic": "T"}) in slack.calls
    assert (
        "conversations_invite",
        {"channel": "C9", "users": ["U1", "U2"], "force": True},
    ) in slack.calls


def test_name_taken_uses_existing_private_channel():
    writes = []
    slack = FakeSlack(
        conversations_create=slack_error("name_taken"),
        conversations_list=[
            {"channels": [], "response_metadata": {"next_cursor": "next"}},
            {
                "channels": [{"id": "C7", "name": "pass-1", "is_private": True}],
                "response_metadata": {"next_cursor": ""},
            },
        ],
    )
    assert job.process_proposal(
        "1", api_for([entry()], writes), job.SlackOps(slack), CONFIG
    )
    assert writes == [[{"channel_name": "pass-1", "channel_id": "C7"}]]
    assert [
        args.get("cursor")
        for method, args in slack.calls
        if method == "conversations_list"
    ] == [None, "next"]


def test_name_taken_not_found_fails():
    writes = []
    slack = FakeSlack(conversations_create=slack_error("name_taken"))
    assert not job.process_proposal(
        "1", api_for([entry()], writes), job.SlackOps(slack), CONFIG
    )
    assert writes == []


@pytest.mark.parametrize(
    "info",
    [
        slack_error("channel_not_found"),
        {"channel": {"id": "C1", "is_private": True, "is_archived": True}},
    ],
)
def test_stored_unusable_channel_is_failure(info):
    writes = []
    slack = FakeSlack(conversations_info=info)
    assert not job.process_proposal(
        "1", api_for([entry(stored_id="C1")], writes), job.SlackOps(slack), CONFIG
    )
    assert writes == []
    assert not any(method == "conversations_create" for method, args in slack.calls)


def test_stored_channel_not_reregistered():
    writes = []
    assert job.process_proposal(
        "1", api_for([entry(stored_id="C1")], writes), job.SlackOps(FakeSlack()), CONFIG
    )
    assert writes == []


def test_unknown_email_counted_not_raised():
    plan = job.ChannelPlan(
        "pass-1", "T", "C1", (), ("absent@example.org", "member@example.org")
    )
    slack = FakeSlack(
        users_lookupByEmail=[slack_error("users_not_found"), {"user": {"id": "U5"}}]
    )
    ops = job.SlackOps(slack)
    ops.resolve(plan)
    assert ops.sync("C1", plan) == 1
    assert (
        "conversations_invite",
        {"channel": "C1", "users": ["U5"], "force": True},
    ) in slack.calls


def test_main_continues_after_failure(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        if "/proposal/1/" in request.url.path:
            return httpx.Response(500)
        return httpx.Response(200, json=[entry()] if request.method == "GET" else [])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    api = job.Nsls2Api(ENV["NSLS2API_URL"], ENV["NSLS2API_KEY"], client)
    monkeypatch.setattr(job, "Nsls2Api", lambda *args: api)
    monkeypatch.setattr(job, "WebClient", lambda *args, **kwargs: FakeSlack())
    assert (
        job.main(
            ["--beamline", "BMM", "--proposal", "1", "--proposal", "2", "--apply"], ENV
        )
        == 1
    )
    assert sum("/proposal/1/" in r.url.path for r in requests) == 3
    assert any(r.method == "PUT" and "/proposal/2/" in r.url.path for r in requests)


def test_registers_id_even_when_topic_sync_fails():
    writes = []
    slack = FakeSlack(conversations_setTopic=slack_error("missing_scope"))
    assert not job.process_proposal(
        "1", api_for([entry()], writes), job.SlackOps(slack), CONFIG
    )
    assert writes == [[{"channel_name": "pass-1", "channel_id": "C9"}]]


def test_slack_retry_honors_retry_after_and_bounds_wait(monkeypatch):
    waits = []
    monkeypatch.setattr(time, "sleep", waits.append)
    slack = FakeSlack(
        conversations_info=[
            slack_error("ratelimited", 429, {"Retry-After": "2"}),
            {"channel": {"id": "C1", "is_private": True}},
        ]
    )
    assert (
        job.SlackOps(slack).resolve(job.ChannelPlan("pass-1", "", "C1", (), ())) == "C1"
    )
    assert 2.0 in waits
    slack = FakeSlack(
        conversations_info=slack_error("ratelimited", 429, {"Retry-After": "120"})
    )
    with pytest.raises(job.ChannelError):
        job.SlackOps(slack).resolve(job.ChannelPlan("pass-1", "", "C1", (), ()))
    assert 120 not in waits


def test_members_pagination_prevents_redundant_invites():
    slack = FakeSlack(
        conversations_members=[
            {"members": ["U1"], "response_metadata": {"next_cursor": "next"}},
            {"members": ["U2", "U3"], "response_metadata": {"next_cursor": ""}},
        ]
    )
    writes = []
    assert job.process_proposal(
        "1", api_for([entry()], writes), job.SlackOps(slack), CONFIG
    )
    assert not any(method == "conversations_invite" for method, args in slack.calls)


def test_slack_transport_failure_does_not_stop_next_channel():
    writes = []
    slack = FakeSlack(
        conversations_create=[
            OSError("synthetic transport failure"),
            {"channel": {"id": "C9", "is_private": True}},
        ]
    )
    assert not job.process_proposal(
        "1",
        api_for([entry(), entry("pass-1-bmm")], writes),
        job.SlackOps(slack),
        CONFIG,
    )
    assert writes == [[{"channel_name": "pass-1-bmm", "channel_id": "C9"}]]
