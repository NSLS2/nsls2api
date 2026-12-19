import base64
import datetime
import os
from pathlib import Path

import httpx2
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from nsls2api_graph_lookup.auth import TokenError
from nsls2api_graph_lookup.graph import GraphClient
from nsls2api_graph_lookup.metrics import Metrics

OU = "OU=CAM - Users,OU=Accounts,DC=bnl,DC=gov"


@pytest.fixture(autouse=True)
def no_otel_environment(monkeypatch):
    """Tests start without OpenTelemetry settings, so nothing is pushed by accident."""
    for name in list(os.environ):
        if name.startswith(("OTEL_", "LOKI_")):
            monkeypatch.delenv(name)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def make_key_and_certificate(common_name: str = "test"):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + datetime.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return key_pem, certificate


@pytest.fixture
def key_and_certificate(tmp_path: Path):
    """A key file, and a certificate file in the base64 DER form that bicep keeps."""
    key_pem, certificate = make_key_and_certificate()
    key_file = tmp_path / "key.pem"
    key_file.write_bytes(key_pem)
    certificate_file = tmp_path / "cert.cer"
    certificate_file.write_bytes(
        base64.b64encode(certificate.public_bytes(serialization.Encoding.DER))
    )
    return key_file, certificate_file, certificate


class FakeTokens:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[bool] = []

    async def token(self, *, force_refresh: bool = False) -> str:
        self.calls.append(force_refresh)
        if self.fail:
            raise TokenError("sign-in failed")
        return "test-token"


class FakeGraph:
    """Answers Graph requests from a list of responses, and records the requests."""

    def __init__(self, *responses) -> None:
        self.responses = list(responses)
        self.requests: list[httpx2.Request] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        response = (
            self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        )
        if isinstance(response, Exception):
            raise response
        return response


def users(*items: dict) -> httpx2.Response:
    return httpx2.Response(200, json={"value": list(items)})


def account(
    sam: str | None = "jdoe", life: str = "12345", dn: str | None = None, **extra
):
    item = {
        "id": "00000000-0000-0000-0000-000000000001",
        "employeeId": life,
        "onPremisesSamAccountName": sam,
        "onPremisesDistinguishedName": dn if dn is not None else f"CN=Jane Doe,{OU}",
        "mail": "jdoe@bnl.gov",
        "displayName": "Jane Doe",
        "givenName": "Jane",
        "surname": "Doe",
        "accountEnabled": True,
        "employeeType": "1",
    }
    return item | extra


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def make_graph(sleeps):
    def make(
        *responses, tokens=None, **options
    ) -> tuple[GraphClient, FakeGraph, FakeTokens]:
        fake = FakeGraph(*responses)
        tokens = tokens or FakeTokens()

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)

        client = GraphClient(
            httpx2.AsyncClient(transport=httpx2.MockTransport(fake)),
            tokens,
            metrics=Metrics(),
            sleep=sleep,
            **options,
        )
        return client, fake, tokens

    return make
