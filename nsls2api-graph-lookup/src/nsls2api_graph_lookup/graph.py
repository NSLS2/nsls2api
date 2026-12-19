"""Look up accounts in Microsoft Graph.

A lookup has three outcomes, and they must stay apart: a User (found), None (Graph
answered and no account matches) and LookupFailed (no usable answer). Treating a fault
as "not found" could incorrectly empty the proposal groups.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx2

from nsls2api_graph_lookup.auth import TokenError, TokenProvider
from nsls2api_graph_lookup.metrics import Metrics
from nsls2api_graph_lookup.models import User

log = logging.getLogger(__name__)

SELECT = (
    "id,employeeId,onPremisesSamAccountName,onPremisesDistinguishedName,mail,"
    "displayName,givenName,surname,accountEnabled,onPremisesExtensionAttributes"
)
MAX_BACKOFF = 5.0
SAM_ACCOUNT_NAME = "onPremisesSamAccountName"
MISSING = object()

# Graph returns a long result in pages. A lookup that matches more accounts than this many
# pages hold is not a lookup of one person, so it fails instead of guessing.
MAX_PAGES = 5


class LookupFailed(Exception):
    """Graph gave no usable answer. `reason` is a short code, safe to return."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def odata_string(value: str) -> str:
    """Escape a value for an OData single-quoted string."""
    return value.replace("'", "''")


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _extension(obj: dict[str, Any], name: str) -> str:
    ext = obj.get("onPremisesExtensionAttributes")
    return _text(ext.get(name)) if isinstance(ext, dict) else ""


def _extension13(obj: dict[str, Any]) -> str:
    return _extension(obj, "extensionAttribute13")


def _person_type(obj: dict[str, Any]) -> str:
    """The type of person (Employee, Other Guest, ...), which BNL keeps in extensionAttribute11."""
    return _extension(obj, "extensionAttribute11")


_HEX_PAIR = re.compile(r"[0-9A-Fa-f]{2}")


def split_dn(dn: str) -> list[str]:
    """The components of a distinguished name (RFC 4514), escapes resolved and case folded.

    A comma that is escaped (``\\,`` or ``\\2C``) is part of a value, not a separator, so
    ``CN=Jane\\,OU=CAM - Users,OU=Service`` is two components, and neither is the OU
    ``CAM - Users``. Spaces around a component are ignored.
    """
    components: list[str] = []
    current: list[str] = []
    i = 0
    while i < len(dn):
        char = dn[i]
        if char == "\\" and i + 1 < len(dn):
            pair = dn[i + 1 : i + 3]
            if _HEX_PAIR.fullmatch(pair):
                current.append(chr(int(pair, 16)))
                i += 3
            else:
                current.append(dn[i + 1])
                i += 2
            continue
        if char == ",":
            components.append("".join(current))
            current = []
        else:
            current.append(char)
        i += 1
    components.append("".join(current))
    return [part.strip().casefold() for part in components if part.strip()]


def is_under(dn: list[str], ou: list[str]) -> bool:
    """Whether the components of ``ou`` appear in ``dn``, next to each other and in order."""
    if not ou:
        return False
    return any(dn[i : i + len(ou)] == ou for i in range(len(dn) - len(ou) + 1))


@dataclass(frozen=True)
class Choice:
    """How one query's matches were resolved, for the answer and for the metrics."""

    account: dict[str, Any] | None
    # none (Graph returned no account), cloud_only (accounts, none with an on-premises
    # username), single (one usable account), preferred_ou (several usable accounts, one
    # under the preferred OU), type_of_person (several under the preferred OU, one of them
    # with a type of person) or ambiguous (several, and they cannot be told apart).
    how: str
    matched: int  # accounts Graph returned
    usable: int  # of those, the accounts that have an on-premises username


def choose_account(
    users: list[dict[str, Any]],
    preferred_ou: str,
    eligible: list[dict[str, Any]] | None = None,
) -> Choice:
    """Pick the account to return from the matches.

    Only accounts with an on-premises username count (a cloud-only account has none).
    One such account is the answer. With several, take the one under the preferred OU.
    If several are under it (a person's own account next to secondary or test accounts that
    carry the same number), take the one that has a type of person, when exactly one has.
    Several accounts that cannot be told apart are not guessed at: ``ambiguous``.

    ``users`` is everything Graph returned, and ``matched`` and ``usable`` count it.
    ``eligible``, when given, is the part of it that may be chosen from, so a rule that
    leaves some accounts out does not hide that Graph returned them.
    """
    pool = users if eligible is None else eligible
    candidates = [u for u in pool if _text(u.get("onPremisesSamAccountName"))]
    matched = len(users)
    usable = sum(1 for u in users if _text(u.get("onPremisesSamAccountName")))
    if not candidates:
        return Choice(None, "cloud_only" if pool else "none", matched, usable)
    if len(candidates) == 1:
        return Choice(candidates[0], "single", matched, usable)
    wanted = split_dn(preferred_ou)
    under_ou = [
        u
        for u in candidates
        if is_under(split_dn(_text(u.get("onPremisesDistinguishedName"))), wanted)
    ]
    if len(under_ou) == 1:
        return Choice(under_ou[0], "preferred_ou", matched, usable)
    typed = [u for u in under_ou if _person_type(u)]
    if len(typed) == 1:
        return Choice(typed[0], "type_of_person", matched, usable)
    return Choice(None, "ambiguous", matched, usable)


def select_account(
    users: list[dict[str, Any]], preferred_ou: str
) -> dict[str, Any] | None:
    """The account to return, None if there is none, or LookupFailed if it is ambiguous."""
    choice = choose_account(users, preferred_ou)
    if choice.how == "ambiguous":
        raise LookupFailed("ambiguous")
    return choice.account


def to_user(obj: dict[str, Any]) -> User:
    return User(
        username=_text(obj.get("onPremisesSamAccountName")),
        life_number=_text(obj.get("employeeId")) or None,
        email=_text(obj.get("mail")) or _extension13(obj) or None,
        display_name=_text(obj.get("displayName")) or None,
        first_name=_text(obj.get("givenName")) or None,
        last_name=_text(obj.get("surname")) or None,
        account_enabled=obj.get("accountEnabled")
        if isinstance(obj.get("accountEnabled"), bool)
        else None,
    )


class GraphClient:
    def __init__(
        self,
        http: httpx2.AsyncClient,
        tokens: TokenProvider,
        *,
        graph_url: str = "https://graph.microsoft.com/v1.0",
        preferred_ou: str = "OU=CAM - Users",
        timeout: float = 10.0,
        max_retries: int = 2,
        max_retry_wait: float = 30.0,
        max_concurrency: int = 8,
        metrics: Metrics | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = http
        self._tokens = tokens
        self._graph_url = graph_url.rstrip("/")
        self._preferred_ou = preferred_ou
        self._timeout = timeout
        self._max_retries = max_retries
        self._max_retry_wait = max_retry_wait
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._metrics = metrics or Metrics()
        self._sleep = sleep

    async def aclose(self) -> None:
        await self._http.aclose()

    async def ready(self) -> bool:
        try:
            await self._tokens.token()
        except TokenError as exc:
            log.warning("not ready: %s", exc)
            return False
        return True

    async def by_life_number(self, life_number: str) -> User | None:
        users = await self._users(f"employeeId eq '{odata_string(life_number)}'")
        return self._pick(users, "life_number")

    async def by_username(self, username: str) -> User | None:
        users = await self._users(
            f"onPremisesSamAccountName eq '{odata_string(username)}'"
        )
        return self._pick(users, "username")

    async def by_email(self, email: str) -> User | None:
        quoted = odata_string(email)
        user = self._pick(await self._users(f"mail eq '{quoted}'"), "email")
        if user is not None:
            return user
        # A BNL-local address is kept in extensionAttribute13, and only when `mail`
        # is empty. Graph cannot filter on "mail is null", so drop the others here.
        users = await self._users(
            f"onPremisesExtensionAttributes/extensionAttribute13 eq '{quoted}'"
        )
        eligible = [u for u in users if not _text(u.get("mail"))]
        return self._pick(users, "email", eligible)

    def _pick(
        self,
        users: list[dict[str, Any]],
        kind: str,
        eligible: list[dict[str, Any]] | None = None,
    ) -> User | None:
        choice = choose_account(users, self._preferred_ou, eligible)
        # Counted per Graph query, so an e-mail lookup that falls back to the second query
        # counts twice.
        self._metrics.selection(kind, choice.matched, choice.usable, choice.how)
        if choice.how == "ambiguous":
            raise LookupFailed("ambiguous")
        return to_user(choice.account) if choice.account is not None else None

    def _wait_for(self, response: httpx2.Response, attempt: int) -> float:
        if response.status_code == 429:
            try:
                wait = float(response.headers.get("Retry-After", "1"))
            except ValueError:
                wait = 1.0
            return min(max(wait, 1.0), self._max_retry_wait)
        return self.backoff(attempt)

    @staticmethod
    def backoff(attempt: int) -> float:
        return min(0.5 * 2**attempt, MAX_BACKOFF)

    async def _users(self, odata_filter: str) -> list[dict[str, Any]]:
        # $count and ConsistencyLevel make these "advanced queries", which Graph needs
        # for onPremisesSamAccountName and extensionAttribute13, and accepts for the rest.
        params = {
            "$filter": odata_filter,
            "$select": SELECT,
            "$top": "10",
            "$count": "true",
        }
        async with self._semaphore:
            return await self._get_users(params)

    def _record(self, outcome: str) -> None:
        self._metrics.graph_request(outcome)

    def _same_origin(self, url: str) -> bool:
        """Whether ``url`` is on the Graph host: the token must never go anywhere else."""
        wanted, given = urlsplit(self._graph_url), urlsplit(url)
        return (given.scheme, given.netloc) == (wanted.scheme, wanted.netloc)

    async def _get_users(self, params: dict[str, str]) -> list[dict[str, Any]]:
        """All matching accounts, from every page, before any is chosen.

        Choosing from the first page alone could report "not found" because that page held
        only cloud accounts, or miss that two accounts under the preferred OU exist.
        """
        users: list[dict[str, Any]] = []
        url, page_params = f"{self._graph_url}/users", params
        for _ in range(MAX_PAGES):
            page, next_link = await self._get_page(url, page_params)
            users.extend(page)
            if not next_link:
                return users
            if not self._same_origin(next_link):
                log.warning("Graph returned a next page on another host")
                raise LookupFailed("bad_response")
            # The link carries the query, including the filter, so it is used as it is.
            url, page_params = next_link, None
        log.warning("Graph returned more than %s pages", MAX_PAGES)
        raise LookupFailed("too_many_results")

    async def _get_page(
        self, url: str, params: dict[str, str] | None
    ) -> tuple[list[dict[str, Any]], str | None]:
        # Transient faults (a timeout, 429, 5xx) are retried up to max_retries times. A
        # rejected token is replaced once, whatever is left of that budget: it is not a
        # transient fault, and a revoked token would otherwise fail every lookup until it
        # expires.
        transient_retries = 0
        refreshed = False
        force_refresh = False
        while True:
            try:
                token = await self._tokens.token(force_refresh=force_refresh)
            except TokenError as exc:
                log.warning("no Graph token: %s", exc)
                raise LookupFailed("token") from exc
            force_refresh = False
            try:
                response = await self._http.get(
                    url,
                    params=params,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "ConsistencyLevel": "eventual",
                    },
                    timeout=self._timeout,
                )
            except httpx2.HTTPError as exc:
                self._record("unreachable")
                log.warning("cannot reach Graph (%s)", type(exc).__name__)
                if transient_retries >= self._max_retries:
                    raise LookupFailed("graph_unreachable") from exc
                await self._sleep(self.backoff(transient_retries))
                transient_retries += 1
                continue

            status = response.status_code
            if status == 200:
                self._record("ok")
                return self._parse(response)
            if status == 401 and not refreshed:
                self._record("unauthorized")
                refreshed = True
                force_refresh = True
                continue
            if status == 429 or status >= 500:
                self._record("throttled" if status == 429 else "error")
                log.warning("Graph answered HTTP %s", status)
                if transient_retries >= self._max_retries:
                    raise LookupFailed(
                        "graph_throttled" if status == 429 else "graph_error"
                    )
                await self._sleep(self._wait_for(response, transient_retries))
                transient_retries += 1
                continue
            self._record("error")
            hint = (
                "; check that the app has User.Read.All admin consent"
                if status == 403
                else ""
            )
            log.warning("Graph answered HTTP %s%s", status, hint)
            raise LookupFailed("graph_error")

    @staticmethod
    def _parse(response: httpx2.Response) -> tuple[list[dict[str, Any]], str | None]:
        try:
            body = response.json()
        except ValueError as exc:
            raise LookupFailed("bad_response") from exc
        value = body.get("value") if isinstance(body, dict) else None
        if not isinstance(value, list) or not all(isinstance(u, dict) for u in value):
            raise LookupFailed("bad_response")
        for user in value:
            # The query selects this field, so Graph returns it, as null for an account
            # that has no on-premises username. An account without it, or with something
            # else in it, is an unusable answer, not a cloud-only account.
            sam = user.get(SAM_ACCOUNT_NAME, MISSING)
            if sam is MISSING or not (sam is None or isinstance(sam, str)):
                log.warning(
                    "Graph returned an account without a usable %s", SAM_ACCOUNT_NAME
                )
                raise LookupFailed("bad_response")
        next_link = body.get("@odata.nextLink")
        if next_link is not None and not isinstance(next_link, str):
            raise LookupFailed("bad_response")
        return value, next_link
