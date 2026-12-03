"""Create and maintain proposal Slack channels; preview unless --apply is given."""

import argparse
import logging
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Config:
    facility: str
    enabled_beamlines: frozenset[str]


@dataclass(frozen=True)
class ChannelPlan:
    name: str
    topic: str
    stored_id: str | None
    member_ids: tuple[str, ...]
    emails: tuple[str, ...]


def select_channels(
    spec: list[dict[str, Any]], enabled: frozenset[str]
) -> list[ChannelPlan]:
    if not spec or not enabled.intersection(
        b.upper() for b in (spec[0].get("beamlines") or [])
    ):
        return []
    plans = []
    for index, channel in enumerate(spec):
        beamlines = [
            b for b in (channel.get("beamlines") or []) if b.upper() in enabled
        ]
        if index and not beamlines:
            continue
        members: list[str] = []
        for beamline in beamlines:
            metadata = channel["beamline_members"][beamline]
            members.extend(metadata.get("slack_channel_managers") or [])
            if metadata.get("slack_beamline_bot_user_id"):
                members.append(metadata["slack_beamline_bot_user_id"])
        plans.append(
            ChannelPlan(
                channel["channel_name"],
                (channel.get("topic") or "")[:250],
                channel.get("channel_id"),
                tuple(dict.fromkeys(members)),
                tuple(channel.get("user_emails") or []),
            )
        )
    return plans


@dataclass(frozen=True)
class Settings:
    api_url: str
    api_key: str = field(repr=False)
    slack_token: str = field(repr=False)


def load_settings(environ: Mapping[str, str]) -> Settings:
    for name in ("NSLS2API_URL", "NSLS2API_KEY", "SLACK_BOT_TOKEN"):
        if not environ.get(name, "").strip():
            raise SystemExit(f"Missing required setting: {name}")
    url = environ["NSLS2API_URL"].rstrip("/")
    if url not in {"https://api.nsls2.bnl.gov", "https://api-dev.nsls2.bnl.gov"}:
        raise SystemExit("Invalid NSLS2API_URL")
    return Settings(url, environ["NSLS2API_KEY"], environ["SLACK_BOT_TOKEN"])


class ChannelError(Exception):
    """A channel cannot safely be created, adopted, or maintained."""


def retry_delay(headers: Mapping[str, Any], attempt: int, waited: float) -> float:
    value = next(
        (value for key, value in headers.items() if key.lower() == "retry-after"), None
    )
    if isinstance(value, list):
        value = value[0] if value else None
    try:
        delay = max(0.0, float(value)) if value is not None else float(2**attempt)
    except (TypeError, ValueError):
        delay = float(2**attempt)
    if not 0 <= delay <= 60 - waited:
        raise ChannelError("retry_budget_exhausted")
    time.sleep(delay)
    return waited + delay


class Nsls2Api:
    def __init__(self, base_url: str, api_key: str, client: httpx.Client):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.client = client

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        waited = 0.0
        for attempt in range(3):
            time.sleep(0.1)
            response = self.client.request(
                method,
                self.base_url + path,
                headers={"Authorization": self.api_key},
                follow_redirects=False,
                **kwargs,
            )
            if (
                response.status_code == 429 or response.status_code >= 500
            ) and attempt < 2:
                waited = retry_delay(response.headers, attempt, waited)
                continue
            response.raise_for_status()
            return response.json()
        raise AssertionError("unreachable")

    def proposal_ids(self, facility: str) -> list[str]:
        cycle = self._request(
            "GET", f"/v1/facility/{quote(facility, safe='')}/cycles/current"
        )["cycle"]
        proposals = self._request(
            "GET",
            f"/v1/facility/{quote(facility, safe='')}/cycle/{quote(cycle, safe='')}/proposals",
        )["proposals"]
        commissioning = self._request(
            "GET", "/v1/proposals/commissioning", params={"facility": facility}
        )["commissioning_proposals"]
        if not isinstance(proposals, list) or not isinstance(commissioning, list):
            raise TypeError("Invalid proposal listing")
        ids = proposals + commissioning
        if any(not isinstance(p, str) or not p for p in ids):
            raise ValueError("Invalid proposal ID")
        return list(dict.fromkeys(ids))

    def channel_spec(self, proposal_id: str) -> list[dict[str, Any]]:
        result = self._request(
            "GET", f"/v1/proposal/{quote(proposal_id, safe='')}/slack-channels/spec"
        )
        if not isinstance(result, list) or any(not isinstance(c, dict) for c in result):
            raise ValueError("Invalid channel specification")
        return result

    def register(self, proposal_id: str, channels: list[dict[str, str]]) -> None:
        self._request(
            "PUT",
            f"/v1/proposal/{quote(proposal_id, safe='')}/slack-channels",
            json=channels,
        )


class SlackOps:
    def __init__(self, client: WebClient):
        self.client = client
        self.channels: dict[str, dict[str, Any]] = {}

    def _call(self, method: str, **kwargs: Any) -> Any:
        waited = 0.0
        for attempt in range(3):
            time.sleep(0.1)
            try:
                return getattr(self.client, method)(**kwargs)
            except SlackApiError as error:
                if (
                    error.response.status_code == 429
                    or error.response.status_code >= 500
                ) and attempt < 2:
                    waited = retry_delay(error.response.headers, attempt, waited)
                    continue
                raise ChannelError(
                    str(error.response.get("error", "slack_error"))
                ) from None
            except OSError:
                raise ChannelError("slack_transport_error") from None
        raise AssertionError("unreachable")

    def _pages(self, method: str, field_name: str, **kwargs: Any) -> list[Any]:
        values: list[Any] = []
        cursor: str | None = None
        seen: set[str] = set()
        while True:
            response = self._call(method, cursor=cursor, limit=1000, **kwargs)
            values.extend(response.get(field_name, []))
            cursor = (response.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                return values
            if cursor in seen:
                raise ChannelError("repeated_pagination_cursor")
            seen.add(cursor)

    def resolve(self, plan: ChannelPlan) -> str:
        if plan.stored_id:
            channel = self._call("conversations_info", channel=plan.stored_id)[
                "channel"
            ]
        else:
            try:
                channel = self._call(
                    "conversations_create", name=plan.name, is_private=True
                )["channel"]
            except ChannelError as error:
                if str(error) != "name_taken":
                    raise
                channel = next(
                    (
                        c
                        for c in self._pages(
                            "conversations_list",
                            "channels",
                            types="private_channel",
                            exclude_archived=True,
                        )
                        if c.get("name") == plan.name
                    ),
                    {},
                )
        channel_id = plan.stored_id or channel.get("id")
        if not isinstance(channel_id, str) or not channel_id:
            raise ChannelError("channel_id_not_found")
        if (
            not channel.get("is_private")
            or channel.get("is_archived")
            or channel.get("is_member") is False
        ):
            raise ChannelError("channel_not_usable")
        self.channels[channel_id] = channel
        return channel_id

    def sync(self, channel_id: str, plan: ChannelPlan) -> int:
        current_topic = (self.channels[channel_id].get("topic") or {}).get("value", "")
        if plan.topic != current_topic:
            self._call("conversations_setTopic", channel=channel_id, topic=plan.topic)
        members = set(
            self._pages("conversations_members", "members", channel=channel_id)
        )
        desired = list(plan.member_ids)
        missing = 0
        for email in plan.emails:
            try:
                user = self._call("users_lookupByEmail", email=email)["user"]
                if not user.get("deleted"):
                    desired.append(user["id"])
            except ChannelError as error:
                if str(error) != "users_not_found":
                    raise
                missing += 1
        invite = [user for user in dict.fromkeys(desired) if user not in members]
        for offset in range(0, len(invite), 1000):
            try:
                response = self._call(
                    "conversations_invite",
                    channel=channel_id,
                    users=invite[offset : offset + 1000],
                    force=True,
                )
            except ChannelError as error:
                if str(error) == "already_in_channel":
                    continue
                raise
            errors = response.get("errors", [])
            if errors:
                log.warning("channel=%s invite_errors=%d", plan.name, len(errors))
                raise ChannelError("partial_invitation_failure")
        return missing


def process_proposal(
    proposal_id: str, api: Nsls2Api, slack: SlackOps | None, config: Config
) -> bool:
    plans = select_channels(api.channel_spec(proposal_id), config.enabled_beamlines)
    registrations: list[dict[str, str]] = []
    success = True
    for plan in plans:
        if slack is None:
            log.info(
                "proposal=%s channel=%s action=preview stored_id=%s members=%d emails=%d",
                proposal_id,
                plan.name,
                bool(plan.stored_id),
                len(plan.member_ids),
                len(plan.emails),
            )
            continue
        try:
            channel_id = slack.resolve(plan)
            if not plan.stored_id:
                registrations.append(
                    {"channel_name": plan.name, "channel_id": channel_id}
                )
            missing = slack.sync(channel_id, plan)
            log.info(
                "proposal=%s channel=%s action=synced missing_workspace_users=%d",
                proposal_id,
                plan.name,
                missing,
            )
        except ChannelError as error:
            log.error("proposal=%s channel=%s error=%s", proposal_id, plan.name, error)
            success = False
    if registrations:
        api.register(proposal_id, registrations)
    return success


def main(argv: list[str] | None = None, environ: Mapping[str, str] = os.environ) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--facility", choices=["nsls2", "lbms", "cfn"], default="nsls2")
    parser.add_argument("--beamline", action="append", default=[])
    parser.add_argument("--proposal", action="append")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    settings = load_settings(environ)
    config = Config(
        args.facility, frozenset(b.strip().upper() for b in args.beamline if b.strip())
    )
    if not config.enabled_beamlines:
        log.warning("No beamlines enabled; nothing to do")
        return 0
    try:
        with httpx.Client(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            api = Nsls2Api(settings.api_url, settings.api_key, client)
            ids = (
                list(dict.fromkeys(args.proposal))
                if args.proposal
                else api.proposal_ids(config.facility)
            )
            slack = (
                SlackOps(
                    WebClient(token=settings.slack_token, timeout=30, retry_handlers=[])
                )
                if args.apply
                else None
            )
            success = True
            for proposal_id in ids:
                try:
                    if not process_proposal(proposal_id, api, slack, config):
                        success = False
                except (
                    httpx.HTTPError,
                    ChannelError,
                    ValueError,
                    KeyError,
                    TypeError,
                ) as error:
                    log.error(
                        "proposal=%s error_type=%s", proposal_id, type(error).__name__
                    )
                    success = False
            return 0 if success else 1
    except (
        httpx.HTTPError,
        ChannelError,
        ValueError,
        KeyError,
        TypeError,
        OSError,
    ) as error:
        log.error("error_type=%s", type(error).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
