import logging

import pytest
from httpx import ASGITransport, AsyncClient

from nsls2api.infrastructure.security import (
    API_KEY_PREFIX,
    generate_api_key,
    verify_api_key,
)
from nsls2api.main import app
from nsls2api.models.apikeys import ApiKey

APP_LOGGER = "uvicorn.error.nsls2api"


def first_eight(key: str) -> str:
    return key[len(API_KEY_PREFIX) : len(API_KEY_PREFIX) + 8]


async def revoke(username, first_eight_chars, key=None):
    headers = {"Authorization": key} if key else {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(
            "/v1/admin/api-key/revoke",
            json={"username": username, "first_eight": first_eight_chars},
            headers=headers,
        )


async def revoke_raw(content, key=None, content_type="application/json"):
    headers = {"Content-Type": content_type}
    if key:
        headers["Authorization"] = key
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.post(
            "/v1/admin/api-key/revoke", content=content, headers=headers
        )


async def is_valid(first_eight_chars: str) -> bool:
    return (await ApiKey.find_one(ApiKey.first_eight == first_eight_chars)).valid


@pytest.mark.anyio
async def test_admin_revokes_a_key(api_key, admin_api_key):
    target = api_key["key"]

    response = await revoke("test_user", first_eight(target), admin_api_key["key"])

    assert response.status_code == 200
    assert response.json() == {
        "username": "test_user",
        "first_eight": first_eight(target),
        "revoked_by": "test_admin",
        "already_revoked": False,
    }
    assert not await is_valid(first_eight(target))
    assert await verify_api_key(target) is None


@pytest.mark.anyio
async def test_revoking_does_not_issue_a_new_key_or_touch_other_keys(
    api_key, admin_api_key
):
    before = await ApiKey.find(ApiKey.username == "test_user").to_list()
    assert len(before) == 1

    await revoke("test_user", first_eight(api_key["key"]), admin_api_key["key"])

    after = await ApiKey.find(ApiKey.username == "test_user").to_list()
    assert len(after) == 1
    admin_key = await verify_api_key(admin_api_key["key"])
    assert admin_key is not None and admin_key.username == "test_admin"


@pytest.mark.anyio
async def test_revoking_twice_is_not_an_error(api_key, admin_api_key):
    for already_revoked in (False, True):
        response = await revoke(
            "test_user", first_eight(api_key["key"]), admin_api_key["key"]
        )

        assert response.status_code == 200
        assert response.json()["already_revoked"] is already_revoked


@pytest.mark.anyio
async def test_a_key_of_another_user_is_not_found(api_key, admin_api_key):
    response = await revoke(
        "test_admin", first_eight(api_key["key"]), admin_api_key["key"]
    )

    assert response.status_code == 404
    assert await is_valid(first_eight(api_key["key"]))


@pytest.mark.anyio
async def test_an_unknown_key_is_not_found(admin_api_key):
    response = await revoke("test_user", "00000000", admin_api_key["key"])

    assert response.status_code == 404


@pytest.mark.anyio
@pytest.mark.parametrize(
    "value", ["abc", "ABCDEF12", "ghijklmn", "123456789", "", "abcd 123"]
)
async def test_first_eight_must_be_eight_lowercase_hex_characters(value, admin_api_key):
    response = await revoke("test_user", value, admin_api_key["key"])

    assert response.status_code == 422


@pytest.mark.anyio
async def test_a_full_key_is_refused_and_not_repeated(api_key, admin_api_key):
    target = api_key["key"]

    response = await revoke("test_user", target, admin_api_key["key"])

    assert response.status_code == 422
    assert target not in response.text
    assert first_eight(target) not in response.text
    assert await is_valid(first_eight(target))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "body",
    [
        '{{"first_eight": "{key}"}}',
        '{{"username": ["{key}"], "first_eight": "00000000"}}',
        '{{"username": "test_user", "first_eight": ["{key}"]}}',
        '{{"username": "test_user", "first_eight": {{"x": "{key}"}}}}',
        '{{"username": "{key}"}}',
        '{{"username": "test_user", "first_eight": "{key}", "extra": "{key}"',
        '["{key}"]',
        '"{key}"',
        "{key}",
    ],
)
async def test_a_malformed_body_does_not_repeat_a_key(body, api_key, admin_api_key):
    target = api_key["key"]

    response = await revoke_raw(body.format(key=target), admin_api_key["key"])

    assert response.status_code == 422
    assert target not in response.text
    assert first_eight(target) not in response.text
    assert "input" not in response.text
    assert await is_valid(first_eight(target))


@pytest.mark.anyio
async def test_the_validation_error_says_where_the_problem_is(admin_api_key):
    response = await revoke_raw('{"first_eight": "00000000"}', admin_api_key["key"])

    assert response.status_code == 422
    errors = response.json()["detail"]
    assert [error["loc"] for error in errors] == [["body", "username"]]
    assert set(errors[0]) == {"loc", "msg", "type"}


@pytest.mark.anyio
async def test_a_bad_body_from_a_user_without_admin_rights_is_still_401(api_key):
    response = await revoke_raw('{"first_eight": "x"}', api_key["key"])

    assert response.status_code == 401


@pytest.mark.anyio
@pytest.mark.parametrize("who", ["user", "none"])
async def test_only_admins_revoke(who, api_key):
    response = await revoke(
        "test_user",
        first_eight(api_key["key"]),
        api_key["key"] if who == "user" else None,
    )

    assert response.status_code == 401
    assert await is_valid(first_eight(api_key["key"]))


@pytest.mark.anyio
async def test_an_admin_cannot_revoke_the_key_that_makes_the_request(admin_api_key):
    mine = admin_api_key["key"]

    response = await revoke("test_admin", first_eight(mine), mine)

    assert response.status_code == 409
    assert await is_valid(first_eight(mine))


@pytest.mark.anyio
async def test_an_admins_own_first_eight_with_another_username_is_not_found(
    api_key, admin_api_key
):
    mine = admin_api_key["key"]

    response = await revoke("test_user", first_eight(mine), mine)

    assert response.status_code == 404
    assert await is_valid(first_eight(mine))


@pytest.mark.anyio
async def test_revoking_logs_only_the_username_first_eight_and_admin(
    api_key, admin_api_key, caplog
):
    target = api_key["key"]
    record = await ApiKey.find_one(ApiKey.first_eight == first_eight(target))

    with caplog.at_level(logging.INFO, logger=APP_LOGGER):
        await revoke("test_user", first_eight(target), admin_api_key["key"])

    assert (
        f"Revoked API key {first_eight(target)} of user test_user (by test_admin)"
        in caplog.text
    )
    assert target not in caplog.text
    assert admin_api_key["key"] not in caplog.text
    assert record.hashed_key not in caplog.text


@pytest.mark.anyio
async def test_a_new_key_that_repeats_a_first_eight_is_replaced(api_key, monkeypatch):
    taken = first_eight(api_key["key"])
    values = iter([taken + "ab" * 28, "cd" * 36])
    monkeypatch.setattr(
        "nsls2api.infrastructure.security.secrets.token_hex",
        lambda nbytes: next(values),
    )

    new_key = await generate_api_key(username="test_user")

    assert first_eight(new_key["key"]) == "cdcdcdcd"
    assert await verify_api_key(new_key["key"]) is not None
    assert await verify_api_key(api_key["key"]) is None


@pytest.mark.anyio
async def test_key_generation_gives_up_after_repeated_clashes(api_key, monkeypatch):
    taken = first_eight(api_key["key"])
    monkeypatch.setattr(
        "nsls2api.infrastructure.security.secrets.token_hex",
        lambda nbytes: taken + "ab" * 28,
    )

    with pytest.raises(RuntimeError):
        await generate_api_key(username="test_user")

    assert await verify_api_key(api_key["key"]) is not None
