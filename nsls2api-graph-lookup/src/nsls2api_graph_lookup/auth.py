"""App-only Microsoft Graph tokens, signed in with the app's certificate."""

import asyncio
import logging
import threading
from typing import Protocol

import msal

from nsls2api_graph_lookup.config import Settings
from nsls2api_graph_lookup.credentials import Credentials

log = logging.getLogger(__name__)

SCOPE = "https://graph.microsoft.com/.default"


class TokenError(Exception):
    """No token could be obtained."""


class TokenProvider(Protocol):
    async def token(self, *, force_refresh: bool = False) -> str: ...


class MsalTokenProvider:
    """Tokens through MSAL, which caches them until shortly before they expire.

    The MSAL application contacts Entra when it is created, so it is created on the
    first request, not at start-up: a network fault then fails lookups, not the service.
    """

    def __init__(self, settings: Settings, credentials: Credentials) -> None:
        self._settings = settings
        self._credentials = credentials
        self._app: msal.ConfidentialClientApplication | None = None
        self._init_lock = threading.Lock()
        self._lock = asyncio.Lock()

    def _application(self) -> msal.ConfidentialClientApplication:
        with self._init_lock:
            if self._app is None:
                settings = self._settings
                verify = str(settings.ca_bundle) if settings.ca_bundle else True
                self._app = msal.ConfidentialClientApplication(
                    settings.client_id,
                    authority=f"{settings.authority_url}/{settings.tenant_id}",
                    client_credential={
                        "private_key": self._credentials.private_key_pem,
                        "thumbprint": self._credentials.thumbprint,
                    },
                    verify=verify,
                    timeout=settings.request_timeout,
                )
            return self._app

    def _acquire(self, force_refresh: bool) -> str:
        try:
            app = self._application()
            if force_refresh:
                app.remove_tokens_for_client()
            result = app.acquire_token_for_client(scopes=[SCOPE])
        except Exception as exc:  # MSAL raises ValueError, requests errors and more
            raise TokenError(f"sign-in failed ({type(exc).__name__})") from exc
        token = result.get("access_token")
        if not token:
            # The error code only: the description can carry correlation details.
            raise TokenError(f"Entra refused the sign-in ({result.get('error')})")
        return token

    async def token(self, *, force_refresh: bool = False) -> str:
        async with self._lock:  # one sign-in at a time; the others read the cache
            return await asyncio.to_thread(self._acquire, force_refresh)
