import httpx2
import pytest

from nsls2api_graph_lookup.__main__ import listen_options
from nsls2api_graph_lookup.app import create_app
from nsls2api_graph_lookup.config import Settings
from nsls2api_graph_lookup.logs import configure_logging
from tests.conftest import FakeTokens, account, users


@pytest.fixture
def client_for(make_graph):
    def make(*responses, **kwargs):
        graph, fake, _ = make_graph(*responses, **kwargs)
        app = create_app(graph=graph)
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://lookup"
        )
        return http, fake

    return make


async def test_found(client_for):
    http, _ = client_for(users(account()))
    response = await http.get("/v1/users/by-life-number/12345")
    assert response.status_code == 200
    assert response.json()["username"] == "jdoe"
    assert set(response.json()) == {
        "username",
        "life_number",
        "email",
        "display_name",
        "first_name",
        "last_name",
        "account_enabled",
    }


async def test_not_found_is_404(client_for):
    http, _ = client_for(users())
    response = await http.get("/v1/users/by-username/nobody")
    assert response.status_code == 404
    assert response.json() == {"error": "not_found"}


async def test_a_failure_is_503_and_never_404(client_for):
    http, _ = client_for(httpx2.Response(500), max_retries=0)
    response = await http.get("/v1/users/by-life-number/12345")
    assert response.status_code == 503
    assert response.json() == {"error": "lookup_failed", "reason": "graph_error"}


async def test_a_missing_token_is_503(client_for):
    http, fake = client_for(users(account()), tokens=FakeTokens(fail=True))
    response = await http.get("/v1/users/by-life-number/12345")
    assert response.status_code == 503
    assert response.json()["reason"] == "token"
    assert fake.requests == []


@pytest.mark.parametrize(
    "path",
    [
        "/v1/users/by-life-number/12 34",
        "/v1/users/by-life-number/1'2",
        "/v1/users/by-life-number/" + "1" * 65,
        "/v1/users/by-username/a'%20or%20'1'='1",
        "/v1/users/by-email/no-at-sign",
        "/v1/users/by-email/a%20b@bnl.gov",
    ],
)
async def test_malformed_identifiers_are_422_and_reach_no_one(client_for, path):
    http, fake = client_for(users(account()))
    response = await http.get(path)
    assert response.status_code == 422
    assert fake.requests == []


async def test_by_email(client_for):
    http, fake = client_for(users(account()))
    response = await http.get("/v1/users/by-email/jdoe@bnl.gov")
    assert response.status_code == 200
    assert fake.requests[0].url.params["$filter"] == "mail eq 'jdoe@bnl.gov'"


async def test_health_and_readiness(client_for):
    http, _ = client_for(users())
    assert (await http.get("/healthz")).json() == {"status": "ok"}
    assert (await http.get("/readyz")).status_code == 200


async def test_not_ready_without_a_token(client_for):
    http, _ = client_for(users(), tokens=FakeTokens(fail=True))
    response = await http.get("/readyz")
    assert response.status_code == 503
    assert (await http.get("/healthz")).status_code == 200


async def test_metrics_count_results_without_identifiers(client_for):
    http, _ = client_for(users(account()), users())
    await http.get("/v1/users/by-life-number/12345")
    await http.get("/v1/users/by-username/someone-private")
    text = (await http.get("/metrics")).text
    assert 'graph_lookup_lookups_total{kind="life_number",result="found"} 1.0' in text
    assert "someone-private" not in text


async def test_logs_hold_no_identifier(client_for, caplog):
    configure_logging("DEBUG")
    http, _ = client_for(httpx2.Response(500), max_retries=0)
    with caplog.at_level("DEBUG"):
        await http.get("/v1/users/by-life-number/998877")
    assert "998877" not in caplog.text
    assert "reason=graph_error" in caplog.text


def test_there_is_no_docs_page():
    from tests.conftest import FakeGraph  # noqa: F401

    app = create_app(graph=object())  # type: ignore[arg-type]
    assert app.docs_url is None


def settings(**options):
    base = {
        "tenant_id": "t",
        "client_id": "c",
        "key_file": "/k",
        "certificate_file": "/c",
    }
    return Settings(**(base | options))


def test_listens_on_the_socket_systemd_passes():
    options = listen_options(settings(), {"LISTEN_PID": "42", "LISTEN_FDS": "1"}, 42)
    assert options == {"fd": 3}


def test_ignores_a_socket_meant_for_another_process():
    options = listen_options(settings(), {"LISTEN_PID": "7", "LISTEN_FDS": "1"}, 42)
    assert options == {"host": "127.0.0.1", "port": 8081}


def test_listens_on_a_unix_socket_when_asked():
    options = listen_options(settings(listen_socket="/run/x/lookup.sock"), {}, 42)
    assert options == {"uds": "/run/x/lookup.sock"}


async def test_a_ca_bundle_is_used_through_an_ssl_context(
    key_and_certificate, tmp_path
):
    from cryptography.hazmat.primitives import serialization

    from nsls2api_graph_lookup.app import build_graph_client
    from nsls2api_graph_lookup.metrics import Metrics

    key_file, certificate_file, certificate = key_and_certificate
    bundle = tmp_path / "ca.pem"
    bundle.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    options = settings(
        key_file=key_file, certificate_file=certificate_file, ca_bundle=bundle
    )
    graph = build_graph_client(options, Metrics())
    await graph.aclose()


async def test_an_unexpected_error_is_503_and_logs_only_its_type(client_for, caplog):
    class Broken:
        async def by_life_number(self, value):
            raise RuntimeError("http://graph/users?$filter=employeeId eq '998877'")

    from nsls2api_graph_lookup.metrics import Metrics

    app = create_app(graph=Broken(), metrics=Metrics())
    http = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://lookup"
    )
    with caplog.at_level("DEBUG"):
        response = await http.get("/v1/users/by-life-number/998877")
    assert response.status_code == 503
    assert response.json() == {"error": "lookup_failed", "reason": "internal"}
    assert "type=RuntimeError" in caplog.text
    assert "998877" not in caplog.text
    assert "Traceback" not in caplog.text
