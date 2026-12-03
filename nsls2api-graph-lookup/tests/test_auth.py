from typing import ClassVar

import pytest

from nsls2api_graph_lookup import auth
from nsls2api_graph_lookup.auth import MsalTokenProvider, TokenError
from nsls2api_graph_lookup.config import Settings
from nsls2api_graph_lookup.credentials import Credentials


class FakeApplication:
    created: ClassVar[list["FakeApplication"]] = []

    def __init__(self, client_id, **kwargs):
        self.client_id = client_id
        self.kwargs = kwargs
        self.removed = 0
        self.result = {"access_token": "tok"}
        FakeApplication.created.append(self)

    def acquire_token_for_client(self, scopes):
        self.scopes = scopes
        return self.result

    def remove_tokens_for_client(self):
        self.removed += 1


@pytest.fixture
def provider(monkeypatch):
    FakeApplication.created = []
    monkeypatch.setattr(auth.msal, "ConfidentialClientApplication", FakeApplication)
    settings = Settings(
        tenant_id="tenant-1",
        client_id="client-1",
        key_file="/k",
        certificate_file="/c",
    )
    return MsalTokenProvider(settings, Credentials("PEM", "ABCD"))


async def test_signs_in_with_the_certificate_for_graph(provider):
    assert await provider.token() == "tok"
    app = FakeApplication.created[0]
    assert app.client_id == "client-1"
    assert app.kwargs["authority"] == "https://login.microsoftonline.com/tenant-1"
    assert app.kwargs["client_credential"] == {
        "private_key": "PEM",
        "thumbprint": "ABCD",
    }
    assert app.scopes == ["https://graph.microsoft.com/.default"]


async def test_the_application_is_created_once_and_only_when_needed(provider):
    assert FakeApplication.created == []
    await provider.token()
    await provider.token()
    assert len(FakeApplication.created) == 1


async def test_force_refresh_drops_the_cached_token(provider):
    await provider.token(force_refresh=True)
    assert FakeApplication.created[0].removed == 1


async def test_a_refusal_names_the_error_code_only(provider):
    await provider.token()
    FakeApplication.created[0].result = {
        "error": "invalid_client",
        "error_description": "AADSTS700027 secret-looking details",
    }
    with pytest.raises(TokenError) as caught:
        await provider.token()
    assert "invalid_client" in str(caught.value)
    assert "AADSTS" not in str(caught.value)


async def test_a_sign_in_exception_becomes_a_token_error(provider, monkeypatch):
    def boom(*args, **kwargs):
        raise ValueError("bad key material: -----BEGIN PRIVATE KEY-----")

    monkeypatch.setattr(auth.msal, "ConfidentialClientApplication", boom)
    with pytest.raises(TokenError) as caught:
        await provider.token()
    assert "ValueError" in str(caught.value)
    assert "PRIVATE KEY" not in str(caught.value)
