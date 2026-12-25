"""What the library says when the cloud refuses or fails."""

import asyncio
import time

from aioresponses import CallbackResult, aioresponses
import pytest

from pybticino import ApiError, AsyncAccount, AuthError, AuthHandler
from pybticino.const import BASE_URL, SETCONFIGS_ENDPOINT, TURN_BASE_URL, TURN_ENDPOINT

from .conftest import (
    HOMESDATA_URL,
    MOCK_BRIDGE_ID,
    MOCK_HOME_ID,
    MOCK_LOCK_ID,
    SETSTATE_URL,
    TOKEN_URL,
    build_homesdata_response,
    build_token_response,
)


@pytest.fixture
async def auth():
    """Return a handler holding a valid token."""
    handler = AuthHandler("user@example.com", "secret")
    handler.set_tokens("token-1", "refresh-1", expires_at=time.time() + 1000)
    yield handler
    await handler.close_session()


@pytest.fixture
async def account(auth):
    """Return an account that knows its home."""
    account = AsyncAccount(auth)
    with aioresponses() as m:
        m.post(HOMESDATA_URL, payload=build_homesdata_response())
        await account.async_update_topology()
    return account


def _requests(m, url):
    return next(calls for key, calls in m.requests.items() if str(key[1]) == url)


@pytest.mark.parametrize(
    ("status", "body", "message", "token_rejected"),
    [
        (403, {"error": {"code": 13, "message": "Device does not belong to the home"}}, "does not belong", False),
        (403, {"error": {"code": 2, "message": "Invalid access token"}}, "Invalid access token", True),
        (403, {"error": {"code": 3, "message": "Access token expired"}}, "expired", True),
        (401, {"error": "unauthorized"}, "unauthorized", True),
        (429, {"error": {"code": 26, "message": "User usage reached"}}, "usage", False),
        (500, None, "oops", False),
    ],
)
async def test_an_http_error_keeps_its_status_and_message(account, status, body, message, token_rejected):
    """A caller can tell a refused token from a rate limit from an outage."""
    with aioresponses() as m:
        m.post(HOMESDATA_URL, status=status, **({"payload": body} if body else {"body": "oops"}))
        with pytest.raises(ApiError, match=message) as err:
            await account.async_update_topology()
    assert err.value.status_code == status
    assert err.value.token_rejected is token_rejected


async def test_a_timeout_is_a_408(account):
    """A cloud that does not answer is not an unknown error."""
    with aioresponses() as m:
        m.post(HOMESDATA_URL, exception=TimeoutError())
        with pytest.raises(ApiError) as err:
            await account.async_update_topology()
    assert err.value.status_code == 408


async def test_opening_a_door_sends_the_exact_command(account):
    """The one request that must never change unnoticed."""
    with aioresponses() as m:
        m.post(SETSTATE_URL, payload={"status": "ok"})
        await account.async_set_module_state(
            MOCK_HOME_ID, MOCK_LOCK_ID, {"lock": False}, timezone="Europe/Rome", bridge_id=MOCK_BRIDGE_ID
        )
        (request,) = _requests(m, SETSTATE_URL)
    assert request.kwargs["json"]["home"] == {
        "id": MOCK_HOME_ID,
        "timezone": "Europe/Rome",
        "modules": [{"id": MOCK_LOCK_ID, "lock": False, "bridge": MOCK_BRIDGE_ID}],
    }
    assert request.kwargs["headers"]["Authorization"] == "Bearer token-1"


@pytest.mark.parametrize("wrap", [lambda errors: {"errors": errors}, lambda errors: {"body": {"errors": errors}}])
async def test_a_command_refused_inside_a_200_raises(account, wrap):
    """The request went through and the door stayed shut."""
    refused = {"status": "ok", **wrap([{"code": 5, "command": "lock", "id": MOCK_LOCK_ID}])}
    with aioresponses() as m:
        m.post(SETSTATE_URL, payload=refused)
        m.post(BASE_URL + SETCONFIGS_ENDPOINT, payload=refused)
        with pytest.raises(ApiError, match=r"refused.*'code': 5"):
            await account.async_set_module_state(MOCK_HOME_ID, MOCK_LOCK_ID, {"lock": False})
        with pytest.raises(ApiError, match="refused"):
            await account.async_set_do_not_disturb_config(MOCK_HOME_ID, MOCK_BRIDGE_ID, {"enabled": True})


async def test_the_turn_request_goes_to_its_own_host(auth):
    """TURN credentials come from another host, with the same headers."""
    servers = [{"urls": ["turn:x"], "username": "u", "credential": "c"}]
    with aioresponses() as m:
        m.post(TURN_BASE_URL + TURN_ENDPOINT, payload={"body": {"iceServers": servers}})
        m.post(TURN_BASE_URL + TURN_ENDPOINT, status=403, body="no")
        assert await AsyncAccount(auth).async_get_turn_servers() == servers
        with pytest.raises(ApiError) as err:
            await AsyncAccount(auth).async_get_turn_servers()
    assert err.value.status_code == 403


async def test_only_rejected_credentials_are_an_auth_error(auth):
    """An outage during the login must not ask anybody for a new password."""
    with aioresponses() as m:
        m.post(TOKEN_URL, status=400, payload={"error": "invalid_grant"})
        with pytest.raises(AuthError):
            await auth.authenticate()
        for status in (429, 503):
            m.post(TOKEN_URL, status=status, body="later")
            with pytest.raises(ApiError) as err:
                await auth.authenticate()
            assert err.value.status_code == status
        m.post(TOKEN_URL, exception=TimeoutError())
        with pytest.raises(ApiError) as err:
            await auth.authenticate()
        assert err.value.status_code == 408


async def test_an_outage_keeps_the_refresh_token(auth):
    """The refresh token may still be good once the cloud is back."""
    auth.set_tokens("token-1", "refresh-1", expires_at=1)
    with aioresponses() as m:
        m.post(TOKEN_URL, status=503, body="down", repeat=True)
        with pytest.raises(ApiError):
            await auth.get_access_token()
    assert auth._refresh_token == "refresh-1"


async def test_concurrent_callers_share_one_refresh(auth):
    """A refresh token may be good for one use only."""
    auth.set_tokens("token-1", "refresh-1", expires_at=1)

    async def answer(url, **kwargs):
        await asyncio.sleep(0.01)  # long enough for the others to arrive
        return CallbackResult(payload=build_token_response(access_token="token-2"))

    with aioresponses() as m:
        m.post(TOKEN_URL, callback=answer, repeat=True)
        tokens = await asyncio.gather(*(auth.get_access_token() for _ in range(3)))
        assert len(_requests(m, TOKEN_URL)) == 1
    assert tokens == ["token-2"] * 3


async def test_a_refused_token_is_renewed_once_before_it_expires(auth):
    """The second caller holding the same refused token gets the new one."""
    with aioresponses() as m:
        m.post(TOKEN_URL, payload=build_token_response(access_token="token-2"))
        assert await auth.get_access_token(rejected_token="token-1") == "token-2"
        assert await auth.get_access_token(rejected_token="token-1") == "token-2"
        assert len(_requests(m, TOKEN_URL)) == 1


async def test_renewed_tokens_are_handed_to_the_callback():
    """Whoever stores the tokens gets each new pair with its expiry."""
    saved = []

    async def callback(tokens):
        saved.append(tokens)

    handler = AuthHandler("user@example.com", "secret", token_callback=callback)
    with aioresponses() as m:
        m.post(TOKEN_URL, payload=build_token_response("a1", "r1", expires_in=100))
        await handler.authenticate()
        handler._token_expires_at = 1
        m.post(TOKEN_URL, payload=build_token_response("a2", "r2", expires_in=100))
        await handler.get_access_token()
    await handler.close_session()
    assert [(t["access_token"], t["refresh_token"]) for t in saved] == [("a1", "r1"), ("a2", "r2")]
    assert saved[-1]["expires_at"] == pytest.approx(time.time() + 100, abs=5)
