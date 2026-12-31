"""The phone pushes, against a local server that speaks Google's protocol."""

import asyncio
import json
import logging
import re
import time
from unittest.mock import AsyncMock, patch

from firebase_messaging import FcmPushClient
from firebase_messaging.const import GCM_CHECKIN_URL, GCM_REGISTER_URL
from firebase_messaging.proto.checkin_pb2 import AndroidCheckinRequest, AndroidCheckinResponse
from firebase_messaging.proto.mcs_pb2 import Close, DataMessageStanza, HeartbeatPing, LoginResponse
import pytest

from pybticino import AsyncAccount, AuthError, AuthHandler, FcmClient

OFFER = {"session_id": "ring", "data": {"type": "offer"}}
KNOWN = {
    "fcm_token": "known-token",
    "credentials": {"gcm": {"android_id": "7", "security_token": "77", "app_id": "com.netatmo.camera"}},
}


class Google:
    """Google's check-in, registration and push connection."""

    def __init__(self):
        self.connections = []
        self.acks = []
        self.checked_in = []
        self.registered = []
        self.refused = 0  # times register3 says no first, as it does to a new device
        self.check_in_status = 200
        self.silent = False

    async def connect(self, reader, writer):
        self.connections.append(writer)
        try:
            await reader.readexactly(2)  # version and tag of the login request
            if self.silent:
                await reader.read()
                return
            writer.write(FcmPushClient._make_packet(LoginResponse(id="1"), True))
            await reader.read(1000)
            while ack := await reader.read(1000):
                self.acks.append(ack)
        finally:
            writer.close()

    def check_in(self, _url, **kwargs):
        request = AndroidCheckinRequest.FromString(kwargs["data"])
        self.checked_in.append(request.id)
        if self.check_in_status != 200 and request.id:
            return {"status": self.check_in_status, "reason": "refused"}
        device = AndroidCheckinResponse(stats_ok=True, android_id=request.id or 9, security_token=99)
        return {"body": device.SerializeToString()}

    def register(self, _url, **kwargs):
        self.registered.append(kwargs)
        return {"body": "Error=PHONE_REGISTRATION_ERROR" if len(self.registered) <= self.refused else "token=new-token"}

    async def send(self, message):
        self.connections[-1].write(FcmPushClient._make_packet(message, False))
        await asyncio.sleep(0.05)

    async def push(self, push_type="BDIY-rtc", extra_params=OFFER, age=0):
        push = DataMessageStanza(sent=int((time.time() - age) * 1000), persistent_id="1", **{"from": "1"})
        push.category = "com.netatmo.camera"
        push.app_data.add(key="push_type", value=push_type)
        push.app_data.add(
            key="extra_params", value=extra_params if isinstance(extra_params, str) else json.dumps(extra_params)
        )
        await self.send(push)


@pytest.fixture
async def google():
    """Run the push connection, and shorten every wait."""
    google = Google()
    server = await asyncio.start_server(google.connect, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def connect(client):
        client.reader, client.writer = await asyncio.open_connection("127.0.0.1", port)
        client.writer.close = lambda: None  # Google leaves a polite close without an answer
        return True

    with (
        patch.object(FcmPushClient, "_connect", connect),
        patch("pybticino.fcm.RETRY_DELAY_MIN", 0.01),
        patch("pybticino.fcm.REGISTER_RETRY_DELAY", 0),
        patch("pybticino.fcm.QUEUED_OFFER_DELAY", 0.02),
    ):
        yield google
    server.close()


@pytest.fixture
def http(google):
    """Answer the HTTP requests to Google and to the cloud."""
    from aioresponses import CallbackResult, aioresponses

    with aioresponses() as http:
        for url, reply in ((GCM_CHECKIN_URL, google.check_in), (GCM_REGISTER_URL, google.register)):
            http.post(url, callback=lambda *a, reply=reply, **k: CallbackResult(**reply(*a, **k)), repeat=True)
        http.post(re.compile("https://app.netatmo.net/api/.*"), payload={"status": "ok"}, repeat=True)
        yield http


@pytest.fixture
async def listen(http):
    """Return a function that starts a client and waits until it listens."""
    tasks = []

    async def listen(registration=None, callback=None):
        auth = AuthHandler("user@example.com", "secret")
        listen.auth = auth
        auth.get_access_token = AsyncMock(return_value="token")
        listen.received = []

        async def on_message(message):
            listen.received.append(message)

        client = FcmClient(
            AsyncAccount(auth), "HomeAssistant", callback or on_message, registration, listen.stored.append
        )
        tasks.append(asyncio.create_task(client.run()))
        await asyncio.sleep(0.15)
        return tasks[-1]

    listen.stored = []
    yield listen
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await listen.auth.close_session()


def _contexts(http, endpoint="addpushcontext"):
    return [
        call.kwargs["json"]
        for (_method, url), calls in http.requests.items()
        if url.path == f"/api/{endpoint}"
        for call in calls
    ]


async def test_an_offer_sent_only_to_phones_arrives(google, http, listen):
    """The first start registers a phone: with Google, then with the cloud."""
    google.refused = 1
    await listen()
    await google.push()
    assert listen.received == [{"push_type": "BDIY-rtc", "extra_params": OFFER}]
    assert len(google.acks) == 1  # or Google would send it again

    assert google.checked_in == [0]
    assert len(google.registered) == 2
    assert google.registered[0]["headers"]["Authorization"] == "AidLogin 9:99"
    assert [stored["fcm_token"] for stored in listen.stored] == ["new-token"]
    (context,) = _contexts(http)
    assert json.loads(context["credentials"]) == {"device_token": "new-token"}
    assert context["device_version"] == "HomeAssistant"


async def test_a_restart_is_still_the_same_phone(google, http, listen):
    """Every new one would stay on the account for good."""
    await listen(KNOWN)
    await google.push()
    assert len(listen.received) == 1
    assert google.checked_in == [7]
    assert google.registered == listen.stored == []
    assert json.loads(_contexts(http)[0]["credentials"]) == {"device_token": "known-token"}


async def test_a_phone_google_no_longer_knows_is_replaced(google, http, listen):
    """Nothing would arrive on the old token, and it would stay on the account."""
    google.check_in_status = 401
    await listen(KNOWN)
    await google.push()
    assert len(listen.received) == 1
    assert [stored["fcm_token"] for stored in listen.stored] == ["new-token"]
    (dropped,) = _contexts(http, "droppushcontext")
    assert json.loads(dropped["credentials"]) == {"device_token": "known-token"}


async def test_an_outage_at_google_does_not_replace_the_phone(google, listen, caplog):
    """The registration is good, and the client tries again by itself."""
    google.check_in_status = 503
    await listen(KNOWN)
    assert google.registered == google.connections == []
    assert "503" in caplog.text
    await asyncio.sleep(0.5)
    assert len(google.checked_in) < 10  # it waits longer and longer
    google.check_in_status = 200
    await asyncio.sleep(1)
    await google.push()
    assert len(listen.received) == 1


@pytest.mark.parametrize("end", ["close message", "dropped"])
async def test_a_connection_google_ends_is_replaced(end, google, http, listen, caplog):
    """It does so about every hour: nothing the user has to read about."""
    await listen(KNOWN)
    if end == "dropped":
        google.connections[0].close()
    else:
        await google.send(Close())
    await asyncio.sleep(0.15)
    assert len(google.connections) == 2
    await google.push()
    assert len(listen.received) == 1
    assert len(_contexts(http)) == 1
    assert [r.message for r in caplog.records if r.levelname in ("WARNING", "ERROR")] == []


async def test_a_login_without_an_answer_is_tried_again(google, listen, caplog):
    """The connection is up and nothing comes back: no call would ever arrive on it."""
    google.silent = True
    with patch("pybticino.fcm.LOGIN_TIMEOUT", 0.05):
        await listen(KNOWN)
        google.silent = False
        assert "does not answer" in caplog.text
        await asyncio.sleep(0.4)
        await google.push()
    assert len(listen.received) == 1


async def test_a_phone_google_refuses_stays_the_same_one(google, listen):
    """Google refuses the devices it has just met: a new one each time would never get in."""
    google.refused = 6
    await listen()
    assert google.checked_in == [0, 9]
    assert [stored["credentials"]["gcm"]["android_id"] for stored in listen.stored] == ["9"]
    await google.push()
    assert len(listen.received) == 1


async def test_the_log_names_neither_the_phone_nor_the_photos(google, listen, caplog):
    """People paste it into public issues."""
    caplog.set_level("DEBUG", "pybticino")
    await listen(KNOWN)
    await google.push(extra_params={**OFFER, "snapshot_url": "https://example.com/visitor.jpg?key=secret"})
    assert len(listen.received) == 1
    assert "known-token" not in caplog.text
    assert "key=secret" not in caplog.text


async def test_a_connection_that_worked_is_replaced_at_once(google, listen):
    """Somebody could ring while the client waits."""
    with patch("pybticino.fcm.RETRY_DELAY_MIN", 60), patch("pybticino.fcm.STABLE_SECONDS", 0):
        await listen(KNOWN)
        await google.send(Close())
        await asyncio.sleep(0.15)
        assert len(google.connections) == 2


async def test_only_calls_that_still_ring_are_delivered(google, listen):
    """Google keeps the pushes while the client is away; the others come on the WebSocket too."""
    await listen(KNOWN)
    await google.push(age=31)
    await google.push("BDIY-incoming_call")
    assert listen.received == []
    await google.push(age=20)
    assert len(listen.received) == 1


@pytest.mark.parametrize("end", ["rescind", "terminate"])
async def test_a_queued_ring_that_already_ended_is_not_announced(end, google, listen):
    """Google delivers the queued offer and its rescind together right after a restart."""
    end_push = {"session_id": "ring", "data": {"type": end}}
    await listen(KNOWN)
    with patch("pybticino.fcm.QUEUED_OFFER_DELAY", 0.2):
        await google.push("BNCX-rtc", OFFER, age=10)
        await google.push("BNCX-rtc", end_push, age=5)
        await asyncio.sleep(0.25)
    assert listen.received == [{"push_type": "BNCX-rtc", "extra_params": end_push}]


async def test_a_queued_ring_still_going_on_is_announced_without_blocking_heartbeats(google, listen):
    """Waiting for a queued rescind must not hold back heartbeats or other pushes."""
    await listen(KNOWN)
    with patch("pybticino.fcm.QUEUED_OFFER_DELAY", 0.25):
        await google.push("BNCX-rtc", OFFER, age=10)
        assert listen.received == []
        acks_before = len(google.acks)
        await google.send(HeartbeatPing())
        assert len(google.acks) > acks_before
        await asyncio.sleep(0.3)
    assert listen.received == [{"push_type": "BNCX-rtc", "extra_params": OFFER}]


async def test_a_live_offer_is_not_delayed(google, listen):
    """Pushes sent while the client is already listening go straight through."""
    await listen(KNOWN)
    with patch("pybticino.fcm.QUEUED_OFFER_DELAY", 10):
        await google.push("BNCX-rtc", OFFER, age=0)
        assert listen.received == [{"push_type": "BNCX-rtc", "extra_params": OFFER}]


async def test_a_queued_rescind_for_an_earlier_offer_is_still_delivered(google, listen):
    """If the connection dropped mid-ring, the rescind arriving after reconnect must still close it."""
    await listen(KNOWN)
    await google.push("BNCX-rtc", OFFER, age=0)
    assert len(listen.received) == 1
    await google.send(Close())
    await asyncio.sleep(0.15)
    assert len(google.connections) == 2
    rescind = {"session_id": "ring", "data": {"type": "rescind"}}
    await google.push("BNCX-rtc", rescind, age=2)
    assert listen.received[-1] == {"push_type": "BNCX-rtc", "extra_params": rescind}


async def test_only_a_wrong_clock_is_worth_a_warning(google, listen, caplog):
    """A restart brings the calls missed meanwhile, and nothing is wrong with those."""
    await listen(KNOWN)
    await google.push(age=3600)
    assert "Ignoring a call" not in "".join(r.message for r in caplog.records if r.levelno >= logging.WARNING)
    with patch("pybticino.fcm.MAX_PUSH_AGE", -1):  # As if this system were ahead of Google
        await google.push()
    assert "the clock of this system is wrong" in caplog.text
    assert listen.received == []


async def test_a_push_that_fails_does_not_stop_the_next(google, listen):
    """Neither one that is broken, nor one the caller cannot handle."""
    received = AsyncMock(side_effect=[ValueError, None])
    await listen(KNOWN, received)
    await google.push(extra_params="{")
    await google.push()
    await google.push()
    assert received.await_count == 2
    assert len(google.connections) == 1


async def test_a_refused_password_ends_the_client(google, listen):
    """Trying it again and again could lock the account."""
    with patch.object(AsyncAccount, "async_add_push_context", AsyncMock(side_effect=AuthError("no"))):
        task = await listen(KNOWN)
    with pytest.raises(AuthError):
        await task


async def test_a_cancelled_client_leaves_nothing_running(google, listen):
    """Home Assistant cancels it when the entry is unloaded."""
    before = asyncio.all_tasks()
    task = await listen(KNOWN)
    task.cancel()
    await asyncio.wait({task}, timeout=1)
    assert task.done()
    await asyncio.sleep(0.05)
    assert {t for t in asyncio.all_tasks() - before if "connect" not in repr(t.get_coro())} == set()
    assert google.connections[0].is_closing()


async def test_a_cancelled_client_cancels_pending_queued_offers(google, listen):
    """Unloading while a queued offer is waiting leaves no delayed task behind."""
    before = asyncio.all_tasks()
    task = await listen(KNOWN)
    with patch("pybticino.fcm.QUEUED_OFFER_DELAY", 10):
        await google.push("BNCX-rtc", OFFER, age=10)
        task.cancel()
        await asyncio.wait({task}, timeout=1)
    assert task.done()
    await asyncio.sleep(0.05)
    assert listen.received == []
    assert {t for t in asyncio.all_tasks() - before if "connect" not in repr(t.get_coro())} == set()


async def test_a_phone_can_be_taken_off_the_account(http, listen):
    """When the integration is removed, the cloud must stop sending to it."""
    await listen(KNOWN)
    account = AsyncAccount(listen.auth)
    await account.async_drop_push_context("known-token")
    ((call,),) = [calls for (_m, url), calls in http.requests.items() if url.path == "/api/droppushcontext"]
    assert json.loads(call.kwargs["json"]["credentials"]) == {"device_token": "known-token"}
