import httpx2
import pytest

from nsls2api_graph_lookup.graph import (
    MAX_PAGES,
    LookupFailed,
    choose_account,
    is_under,
    odata_string,
    select_account,
    split_dn,
)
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


def typed(person_type: str | None = "Employee", **extra):
    return account(
        onPremisesExtensionAttributes={"extensionAttribute11": person_type}, **extra
    )


async def test_the_one_account_with_a_type_of_person_wins_among_several_under_the_ou(
    make_graph,
):
    own = typed(sam="jdoe")
    secondary = [account(sam="jdoe2"), account(sam="jdoe3")]
    client, _, _ = make_graph(users(*secondary, own))
    assert (await client.by_life_number("12345")).username == "jdoe"


async def test_a_person_with_test_accounts_resolves_to_the_account_with_a_type(
    make_graph,
):
    tests = [account(sam=f"tester{n}") for n in range(1, 7)]
    client, _, _ = make_graph(users(*tests, typed(sam="jdoe")))
    assert (await client.by_life_number("12345")).username == "jdoe"


@pytest.mark.parametrize(
    "accounts",
    [
        pytest.param(lambda: [account(sam="a"), account(sam="b")], id="none-typed"),
        pytest.param(
            lambda: [typed(sam="a"), typed("Other Guest", sam="b")], id="two-typed"
        ),
        pytest.param(
            lambda: [typed("  ", sam="a"), account(sam="b")], id="blank-is-not-typed"
        ),
        pytest.param(
            lambda: [typed(None, sam="a"), account(sam="b")], id="null-is-not-typed"
        ),
    ],
)
async def test_several_under_the_ou_without_exactly_one_type_stay_a_failure(
    make_graph, accounts
):
    client, _, _ = make_graph(users(*accounts()))
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "ambiguous"


async def test_a_type_outside_the_preferred_ou_does_not_decide(make_graph):
    outside = typed(sam="jdoe-svc", dn="CN=Jane Doe,OU=Service,DC=bnl,DC=gov")
    client, _, _ = make_graph(users(account(sam="a"), account(sam="b"), outside))
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "ambiguous"


async def test_one_account_under_the_ou_still_wins_without_a_type(make_graph):
    outside = typed(sam="jdoe-svc", dn="CN=Jane Doe,OU=Service,DC=bnl,DC=gov")
    client, _, _ = make_graph(users(account(sam="jdoe"), outside))
    assert (await client.by_life_number("12345")).username == "jdoe"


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
    # the account is not eligible, but the counts still say that Graph returned it
    assert sorted(selections(client)) == sorted(
        [counted("email", "0", "0", "none"), counted("email", "1", "1", "none")]
    )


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


NEXT = "https://graph.microsoft.com/v1.0/users?$filter=employeeId%20eq%20'12345'&$skiptoken=abc"


def page(*items, next_link=None):
    body = {"value": list(items)}
    if next_link:
        body["@odata.nextLink"] = next_link
    return httpx2.Response(200, json=body)


async def test_the_account_on_a_later_page_is_found(make_graph):
    cloud_only = account(sam=None, dn="")
    client, fake, _ = make_graph(page(cloud_only, next_link=NEXT), page(account()))
    assert (await client.by_life_number("12345")).username == "jdoe"
    assert len(fake.requests) == 2
    # the next link is used as Graph gave it: its query already holds the filter
    assert str(fake.requests[1].url) == NEXT
    assert fake.requests[1].headers["Authorization"] == "Bearer test-token"


async def test_ambiguity_is_judged_across_all_pages(make_graph):
    first = account(sam="a")
    second = account(sam="b")
    client, _, _ = make_graph(page(first, next_link=NEXT), page(second))
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "ambiguous"


async def test_more_pages_than_the_limit_fail_instead_of_guessing(make_graph):
    client, fake, _ = make_graph(page(account(sam=None, dn=""), next_link=NEXT))
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "too_many_results"
    assert len(fake.requests) == MAX_PAGES


async def test_a_next_link_to_another_host_is_not_followed(make_graph):
    elsewhere = "https://evil.example.org/v1.0/users?$skiptoken=abc"
    client, fake, _ = make_graph(page(account(sam=None, dn=""), next_link=elsewhere))
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "bad_response"
    assert len(fake.requests) == 1  # the token was never sent to the other host


async def test_a_next_link_that_is_not_text_is_a_failure(make_graph):
    client, _, _ = make_graph(
        httpx2.Response(200, json={"value": [], "@odata.nextLink": 5})
    )
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "bad_response"


async def test_a_throttled_later_page_is_retried(make_graph, sleeps):
    client, fake, _ = make_graph(
        page(account(sam=None, dn=""), next_link=NEXT),
        httpx2.Response(429, headers={"Retry-After": "2"}),
        page(account()),
    )
    assert (await client.by_life_number("12345")).username == "jdoe"
    assert sleeps == [2.0]
    assert len(fake.requests) == 3


@pytest.mark.parametrize(
    "item",
    [
        {},
        {"id": "x"},
        {"id": "x", "onPremisesSamAccountName": 123},
        {"id": "x", "onPremisesSamAccountName": ["jdoe"]},
        {"id": "x", "onPremisesSamAccountName": {"a": 1}},
    ],
)
async def test_an_account_without_a_usable_username_field_is_a_failure_not_a_404(
    make_graph, item
):
    client, _, _ = make_graph(users(item))
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "bad_response"


async def test_an_explicit_null_username_is_a_cloud_only_account(make_graph):
    client, _, _ = make_graph(users({"id": "x", "onPremisesSamAccountName": None}))
    assert await client.by_life_number("12345") is None


async def test_one_unusable_account_among_good_ones_fails_the_lookup(make_graph):
    client, _, _ = make_graph(users(account(), {"id": "x"}))
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "bad_response"


@pytest.mark.parametrize(
    "dn",
    [
        "CN=Jane\\,OU=CAM - Users,OU=Service,DC=bnl,DC=gov",
        "CN=Jane\\2COU=CAM - Users,OU=Service,DC=bnl,DC=gov",
        "CN=Jane\\2cOU=CAM - Users,OU=Service,DC=bnl,DC=gov",
    ],
)
def test_an_escaped_comma_does_not_put_an_account_under_the_preferred_ou(dn):
    assert is_under(split_dn(dn), split_dn("OU=CAM - Users")) is False
    first = account(sam="a", dn=dn)
    second = account(sam="b", dn="CN=Jane,OU=Service,DC=bnl,DC=gov")
    with pytest.raises(LookupFailed) as caught:
        select_account([first, second], "OU=CAM - Users")
    assert caught.value.reason == "ambiguous"


def test_an_escaped_comma_in_a_name_does_not_hide_the_real_ou():
    real = account(sam="a", dn=f"CN=Doe\\, Jane,{OU}")
    other = account(sam="b", dn="CN=Jane,OU=Service,DC=bnl,DC=gov")
    assert select_account([other, real], "OU=CAM - Users") is real


def test_split_dn_resolves_escapes_and_ignores_case_and_spaces():
    assert split_dn("CN=Doe\\, Jane , OU=CAM - Users,DC=bnl") == [
        "cn=doe, jane",
        "ou=cam - users",
        "dc=bnl",
    ]
    assert split_dn("") == []
    assert split_dn("CN=a\\") == ["cn=a\\"]  # a lone trailing backslash is kept


def test_a_preferred_ou_of_several_components_must_match_next_to_each_other():
    dn = split_dn("CN=x,OU=CAM - Users,OU=Accounts,DC=bnl")
    assert is_under(dn, split_dn("OU=CAM - Users,OU=Accounts")) is True
    assert is_under(dn, split_dn("OU=CAM - Users,DC=bnl")) is False
    assert is_under(dn, []) is False


async def test_a_rejected_token_is_replaced_even_with_retries_disabled(make_graph):
    client, fake, tokens = make_graph(
        httpx2.Response(401), users(account()), max_retries=0
    )
    assert (await client.by_life_number("12345")).username == "jdoe"
    assert tokens.calls == [False, True]
    assert len(fake.requests) == 2


async def test_a_rejected_token_is_replaced_after_the_transient_retries_are_used_up(
    make_graph, sleeps
):
    client, fake, tokens = make_graph(
        httpx2.Response(503),
        httpx2.Response(503),
        httpx2.Response(401),
        users(account()),
        max_retries=2,
    )
    assert (await client.by_life_number("12345")).username == "jdoe"
    assert tokens.calls == [False, False, False, True]
    assert len(fake.requests) == 4
    assert len(sleeps) == 2


async def test_the_refresh_does_not_give_back_the_transient_retries(make_graph):
    client, fake, _ = make_graph(
        httpx2.Response(401), httpx2.Response(503), max_retries=0
    )
    with pytest.raises(LookupFailed) as caught:
        await client.by_life_number("12345")
    assert caught.value.reason == "graph_error"
    assert len(fake.requests) == 2


def cloud(**extra):
    return account(sam=None, dn="", **extra)


@pytest.mark.parametrize(
    ("users", "how", "matched", "usable"),
    [
        ([], "none", 0, 0),
        ([cloud()], "cloud_only", 1, 0),
        ([cloud(), cloud()], "cloud_only", 2, 0),
        ([account()], "single", 1, 1),
        ([account(), cloud()], "single", 2, 1),
        (
            [account(sam="a"), account(sam="b", dn="CN=x,OU=Service,DC=bnl,DC=gov")],
            "preferred_ou",
            2,
            2,
        ),
        (
            [
                account(sam="a", dn="CN=x,OU=Service,DC=bnl,DC=gov"),
                account(sam="b", dn="CN=y,OU=Other,DC=bnl,DC=gov"),
            ],
            "ambiguous",
            2,
            2,
        ),
        (
            [account(sam="a"), account(sam="b"), typed(sam="c"), cloud()],
            "type_of_person",
            4,
            3,
        ),
        ([typed(sam="a"), typed(sam="b")], "ambiguous", 2, 2),
    ],
)
def test_choose_account_says_how_the_matches_were_resolved(users, how, matched, usable):
    choice = choose_account(users, "OU=CAM - Users")
    assert (choice.how, choice.matched, choice.usable) == (how, matched, usable)
    assert (choice.account is None) == (how in {"none", "cloud_only", "ambiguous"})


def selections(client) -> list[str]:
    return [
        line
        for line in client._metrics.render().decode().splitlines()
        if line.startswith("graph_lookup_selections_total")
    ]


def counted(kind: str, matched: str, usable: str, choice: str) -> str:
    # the label order is the one prometheus_client prints: alphabetical
    return (
        f'graph_lookup_selections_total{{choice="{choice}",kind="{kind}",'
        f'matched="{matched}",usable="{usable}"}} 1.0'
    )


async def test_each_query_counts_how_many_accounts_matched_and_how_one_was_chosen(
    make_graph,
):
    client, _, _ = make_graph(
        users(account()),
        users(cloud(), account()),
        users(account(sam="a"), account(sam="b", dn="CN=x,OU=Service,DC=bnl,DC=gov")),
        users(),
    )
    await client.by_life_number("1")
    await client.by_life_number("2")
    await client.by_username("3")
    await client.by_life_number("4")
    assert sorted(selections(client)) == sorted(
        [
            counted("life_number", "1", "1", "single"),
            counted("life_number", "2", "1", "single"),
            counted("username", "2", "2", "preferred_ou"),
            counted("life_number", "0", "0", "none"),
        ]
    )


async def test_a_lookup_settled_by_the_type_of_person_is_counted_as_such(make_graph):
    client, _, _ = make_graph(users(account(sam="a"), account(sam="b"), typed()))
    assert (await client.by_life_number("12345")).username == "jdoe"
    assert selections(client) == [counted("life_number", "3+", "3+", "type_of_person")]


async def test_an_ambiguous_lookup_is_counted_before_it_fails(make_graph):
    client, _, _ = make_graph(users(account(sam="a"), account(sam="b")))
    with pytest.raises(LookupFailed):
        await client.by_life_number("12345")
    assert any('choice="ambiguous"' in line for line in selections(client))


async def test_five_matches_are_one_bucket(make_graph):
    client, _, _ = make_graph(users(*[cloud() for _ in range(5)]))
    assert await client.by_life_number("12345") is None
    assert any(
        'matched="3+"' in line and 'usable="0"' in line for line in selections(client)
    )


async def test_an_email_lookup_that_falls_back_counts_both_queries(make_graph):
    client, _, _ = make_graph(users(), users(account(mail=None)))
    assert (await client.by_email("a@b.example")).username == "jdoe"
    assert sorted(selections(client)) == sorted(
        [counted("email", "0", "0", "none"), counted("email", "1", "1", "single")]
    )


async def test_the_counters_hold_no_identifier(make_graph):
    client, _, _ = make_graph(users(account()))
    await client.by_username("someone-private")
    assert "someone-private" not in client._metrics.render().decode()


def test_eligible_accounts_are_chosen_from_but_all_of_them_are_counted():
    returned = [
        account(sam="a"),
        account(sam="b", dn="CN=x,OU=Service,DC=bnl,DC=gov"),
        cloud(),
    ]
    eligible = [returned[1]]
    choice = choose_account(returned, "OU=CAM - Users", eligible)
    assert (choice.how, choice.matched, choice.usable) == ("single", 3, 2)
    assert choice.account is returned[1]
    none = choose_account(returned, "OU=CAM - Users", [])
    assert (none.how, none.matched, none.usable) == ("none", 3, 2)
    assert none.account is None
