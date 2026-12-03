import httpx2
import pytest

from nsls2api_graph_lookup.graph import LookupFailed, odata_string, select_account
from tests.conftest import OU, account, users


async def test_finds_a_user_by_life_number(make_graph):
    client, _, _ = make_graph(users(account()))
    user = await client.by_life_number("12345")
    assert user.username == "jdoe"
    assert user.life_number == "12345"
    assert user.email == "jdoe@bnl.gov"
    assert user.display_name == "Jane Doe"
    assert user.account_enabled is True


async def test_the_request_asks_for_selected_fields_and_an_advanced_query(make_graph):
    client, fake, _ = make_graph(users(account()))
    await client.by_life_number("12345")
    request = fake.requests[0]
    assert request.url.path == "/v1.0/users"
    assert request.url.params["$filter"] == "employeeId eq '12345'"
    assert request.url.params["$count"] == "true"
    assert "onPremisesSamAccountName" in request.url.params["$select"]
    assert request.headers["ConsistencyLevel"] == "eventual"
    assert request.headers["Authorization"] == "Bearer test-token"


async def test_no_match_is_none_not_a_failure(make_graph):
    client, _, _ = make_graph(users())
    assert await client.by_life_number("99999") is None


async def test_a_cloud_only_account_is_not_found(make_graph):
    client, _, _ = make_graph(users(account(sam=None, dn="")))
    assert await client.by_life_number("12345") is None


async def test_prefers_the_account_under_the_preferred_ou(make_graph):
    other = account(sam="jdoe-svc", dn="CN=Jane Doe,OU=Service,DC=bnl,DC=gov")
    client, _, _ = make_graph(users(other, account()))
    assert (await client.by_life_number("12345")).username == "jdoe"


async def test_accounts_that_cannot_be_told_apart_are_a_failure(make_graph):
    one = account(sam="a")
    two = account(sam="b")
    client, _, _ = make_graph(users(one, two))
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "ambiguous"


def test_ou_match_is_a_whole_rdn():
    near = account(sam="a", dn="CN=X,OU=CAM - Users Extra,DC=bnl,DC=gov")
    exact = account(sam="b", dn=f"CN=X,{OU}")
    assert (
        select_account([near, exact], "OU=CAM - Users")["onPremisesSamAccountName"]
        == "b"
    )


async def test_finds_a_user_by_username(make_graph):
    client, fake, _ = make_graph(users(account()))
    assert (await client.by_username("jdoe")).life_number == "12345"
    assert (
        fake.requests[0].url.params["$filter"] == "onPremisesSamAccountName eq 'jdoe'"
    )


async def test_email_falls_back_to_extension_attribute_13(make_graph):
    local = account(
        mail=None,
        onPremisesExtensionAttributes={"extensionAttribute13": "jd@bnl.local"},
    )
    client, fake, _ = make_graph(users(), users(local))
    user = await client.by_email("jd@bnl.local")
    assert user.username == "jdoe"
    assert user.email == "jd@bnl.local"
    assert len(fake.requests) == 2
    assert "extensionAttribute13" in fake.requests[1].url.params["$filter"]


async def test_email_fallback_ignores_accounts_that_have_a_mail(make_graph):
    has_mail = account(
        mail="other@bnl.gov",
        onPremisesExtensionAttributes={"extensionAttribute13": "jd@bnl.local"},
    )
    client, _, _ = make_graph(users(), users(has_mail))
    assert await client.by_email("jd@bnl.local") is None


async def test_a_quote_in_the_value_is_escaped(make_graph):
    client, fake, _ = make_graph(users())
    await client.by_username("o'brien")
    assert (
        fake.requests[0].url.params["$filter"]
        == "onPremisesSamAccountName eq 'o''brien'"
    )
    assert odata_string("a'b") == "a''b"


async def test_throttling_waits_for_retry_after_then_succeeds(make_graph, sleeps):
    client, fake, _ = make_graph(
        httpx2.Response(429, headers={"Retry-After": "3"}), users(account())
    )
    assert (await client.by_life_number("12345")).username == "jdoe"
    assert sleeps == [3.0]
    assert len(fake.requests) == 2


async def test_retry_after_is_capped(make_graph, sleeps):
    client, _, _ = make_graph(
        httpx2.Response(429, headers={"Retry-After": "9999"}),
        users(account()),
        max_retry_wait=30,
    )
    await client.by_life_number("12345")
    assert sleeps == [30.0]


async def test_throttling_that_does_not_stop_is_a_failure(make_graph, sleeps):
    client, fake, _ = make_graph(httpx2.Response(429), max_retries=2)
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "graph_throttled"
    assert len(fake.requests) == 3
    assert len(sleeps) == 2


async def test_server_errors_are_retried_then_fail(make_graph, sleeps):
    client, fake, _ = make_graph(httpx2.Response(503), max_retries=1)
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "graph_error"
    assert len(fake.requests) == 2
    assert sleeps == [0.5]


async def test_other_client_errors_are_not_retried(make_graph):
    client, fake, _ = make_graph(httpx2.Response(403))
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "graph_error"
    assert len(fake.requests) == 1


async def test_a_timeout_is_retried_then_fails(make_graph):
    client, fake, _ = make_graph(httpx2.ConnectTimeout("slow"), max_retries=1)
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "graph_unreachable"
    assert len(fake.requests) == 2


async def test_a_rejected_token_is_replaced_once(make_graph):
    client, _, tokens = make_graph(httpx2.Response(401), users(account()))
    assert (await client.by_life_number("12345")).username == "jdoe"
    assert tokens.calls == [False, True]


async def test_a_token_that_stays_rejected_is_a_failure(make_graph):
    client, _, tokens = make_graph(httpx2.Response(401), max_retries=3)
    with pytest.raises(LookupFailed):
        await client.by_life_number("12345")
    assert tokens.calls == [False, True]


async def test_no_token_means_no_request_and_a_failure(make_graph):
    from tests.conftest import FakeTokens

    client, fake, _ = make_graph(users(account()), tokens=FakeTokens(fail=True))
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "token"
    assert fake.requests == []


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(200, text="not json"),
        httpx2.Response(200, json=["a"]),
        httpx2.Response(200, json={"value": "x"}),
        httpx2.Response(200, json={"value": ["x"]}),
        httpx2.Response(200, json={}),
    ],
)
async def test_an_unexpected_body_is_a_failure(make_graph, response):
    client, _, _ = make_graph(response)
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "bad_response"
