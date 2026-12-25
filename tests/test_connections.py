"""The two WebSocket clients against a real local server."""

import asyncio
import json
import socket
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import websockets
from websockets.asyncio.server import serve

from pybticino import (
    ApiError,
    AuthError,
    AuthHandler,
    PyBticinoException,
    SessionHandler,
    SignalingClient,
    WebsocketClient,
)

BRIDGE = "00:03:50:aa:bb:cc"
REFUSED_TOKEN = {"code": 2, "message": "Invalid access_token"}


class Cloud:
    """A cloud endpoint whose replies each test sets."""

    def __init__(self):
        self.connections = []
        self.received = []
        self.open = 0
        self.options = {}
        self.reply = self.accept

    @staticmethod
    def accept(message, corr=0):
        """Accept a subscription, and open a session named after the offered module."""
        if message["action"].lower() == "subscribe":
            return {"type": "ack", "status": "ok", "correlation_id": 0}
        if message["data"]["type"] == "offer":
            module = message["data"]["session_description"].get("module_id", "x")
            return {
                "type": "ack",
                "session_id": f"session-{module}",
                "tag_id": f"tag-{module}",
                "correlation_id": message["correlation_id"],
            }
        return None

    async def handle(self, connection):
        self.connections.append(connection)
        self.open += 1
        try:
            async for raw in connection:
                message = json.loads(raw)
                self.received.append(message)
                if (reply := self.reply(message)) is not None:
                    await connection.send(json.dumps(reply))
        finally:
            self.open -= 1

    async def send(self, **message):
        await self.connections[-1].send(json.dumps(message))
        await asyncio.sleep(0.05)

    def sent(self, kind):
        """Return the signaling messages of one type the client has sent."""
        return [m for m in self.received if m.get("data", {}).get("type") == kind]


@pytest.fixture
async def cloud():
    """Run the endpoint and point both clients at it."""
    cloud = Cloud()
    real_connect = websockets.connect
    async with serve(cloud.handle, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]

        async def connect(url, **options):
            cloud.options = options
            return await real_connect(f"ws://127.0.0.1:{port}", **{**options, "ssl": None})

        with patch("websockets.connect", connect):
            yield cloud


@pytest.fixture
def auth():
    """Return a handler that renews token-1 into token-2 when it is refused."""
    handler = AuthHandler("user@example.com", "secret")

    async def get_access_token(*, rejected_token=None):
        return "token-2" if rejected_token else "token-1"

    handler.get_access_token = AsyncMock(side_effect=get_access_token)
    return handler


@pytest.fixture
async def signaling(cloud, auth):
    """Return a connected signaling client."""
    client = SignalingClient(auth)
    await client.connect()
    yield client
    await client.disconnect()


@pytest.fixture
async def push(cloud, auth):
    """Return a push client, not connected yet."""

    async def on_message(message):
        push.received.append(message)

    push = WebsocketClient(auth, on_message)
    push.received = []
    yield push
    await push.disconnect()


def _handler():
    return SimpleNamespace(on_answer=AsyncMock(), on_candidate=AsyncMock(), on_event=AsyncMock())


def _session_handler(mocks):
    return SessionHandler(mocks.on_answer, mocks.on_candidate, mocks.on_event)


@pytest.mark.parametrize("client_name", ["push", "signaling"])
async def test_the_system_probes_an_idle_connection(client_name, cloud, auth, push):
    """Without keepalive, a connection cut by a router looks open for ever."""
    client = push if client_name == "push" else SignalingClient(auth)
    await client.connect()
    sock = client._websocket.transport.get_extra_info("socket")
    assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
    idle = getattr(socket, "TCP_KEEPIDLE", None) or socket.TCP_KEEPALIVE  # macOS has a name of its own
    assert sock.getsockopt(socket.IPPROTO_TCP, idle) == 60
    assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL) == 10
    # The server drops clients that send WebSocket pings.
    assert cloud.options["ping_interval"] is None
    await client.disconnect()


@pytest.mark.parametrize("client_name", ["push", "signaling"])
async def test_a_refused_token_is_renewed_while_subscribing(client_name, cloud, auth, push):
    """The cloud can cancel a token that has not expired yet."""
    client = push if client_name == "push" else SignalingClient(auth)
    cloud.reply = lambda m: {"status": "ok"} if m["access_token"] == "token-2" else {"error": REFUSED_TOKEN}
    await client.connect()
    assert [m["access_token"] for m in cloud.received] == ["token-1", "token-2"]
    await client.disconnect()


async def test_a_token_refused_on_an_open_signaling_connection_is_renewed(cloud, signaling):
    """Before an offer, the connection subscribes again: the token may have been cancelled since."""
    cloud.received.clear()
    refused = {"type": "ack", "status": "error", "correlation_id": 0, "error": REFUSED_TOKEN}
    cloud.reply = lambda m: cloud.accept(m) if m["access_token"] == "token-2" else refused
    await signaling.resubscribe()
    assert [m["access_token"] for m in cloud.received] == ["token-1", "token-2"]
    assert signaling.is_connected


@pytest.mark.parametrize("client_name", ["push", "signaling"])
async def test_a_token_refused_twice_is_a_failed_connection_and_leaves_nothing_open(client_name, cloud, auth, push):
    """The login worked, so this must not look like a wrong password: the caller tries again later."""
    client = push if client_name == "push" else SignalingClient(auth)
    cloud.reply = lambda m: {"error": REFUSED_TOKEN}
    with pytest.raises(PyBticinoException, match="Invalid access_token") as err:
        await client.connect()
    assert not isinstance(err.value, ApiError)
    await asyncio.sleep(0.05)
    assert cloud.open == 0


@pytest.mark.parametrize("client_name", ["push", "signaling"])
async def test_giving_up_on_connecting_leaves_nothing_open(client_name, cloud, auth, push):
    """A connection nobody holds would keep its subscription for ever."""
    client = push if client_name == "push" else SignalingClient(auth)
    cloud.reply = lambda m: None
    connecting = asyncio.create_task(client.connect())
    await asyncio.sleep(0.05)
    assert cloud.open == 1
    connecting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await connecting
    await asyncio.sleep(0.05)
    assert cloud.open == 0


async def test_connecting_again_closes_the_first_push_connection(cloud, push):
    """Two open connections deliver every ring twice."""
    await push.connect()
    await push.connect()
    await asyncio.sleep(0.05)
    assert cloud.open == 1
    await cloud.send(push_type="BNC1-rtc")
    assert len(push.received) == 1


async def test_a_failing_callback_does_not_stop_the_pushes(cloud, auth):
    """One push that breaks the caller must not cost it the next ring."""
    seen = []

    async def on_message(message):
        seen.append(message["n"])
        raise KeyError("bad push")

    client = WebsocketClient(auth, on_message)
    await client.connect()
    await cloud.send(n=1)
    await cloud.send(n=2)
    await client.disconnect()
    assert seen == [1, 2]


async def test_an_abnormal_close_reaches_the_caller(cloud, push):
    """Whoever waits on the listener learns that it has to reconnect."""
    await push.connect()
    await cloud.connections[-1].close(code=1011)
    with pytest.raises(websockets.exceptions.ConnectionClosedError):
        await asyncio.wait_for(push.get_listener_task(), 2)


async def test_a_silent_signaling_connection_is_replaced(cloud, signaling):
    """No ack to a resubscribe means a dead connection: the next one works."""
    signaling.set_session_from_push("ring", "tag", "1", BRIDGE)
    cloud.reply = lambda m: None
    with pytest.raises(PyBticinoException, match="Timeout"):
        await signaling.resubscribe(timeout=0.05)
    assert not signaling.is_connected

    cloud.reply = cloud.accept
    await signaling.ensure_connected()
    await asyncio.sleep(0.05)
    assert signaling.is_connected
    assert cloud.open == 1
    await signaling.send_answer("sdp", "ring", wait_for_ack=False)  # the ring is still answerable


async def test_the_end_of_an_old_connection_leaves_the_new_one_alone(cloud, signaling):
    """The old listener can stop after the new connection has an offer waiting."""
    old_listener, old_socket = signaling._listener_task, signaling._websocket
    signaling._is_connected = False
    await signaling.connect()
    cloud.reply = lambda m: None
    offer = asyncio.create_task(signaling.send_offer(BRIDGE, "sdp", "x"))
    await asyncio.sleep(0.05)
    await old_socket.close()
    await old_listener
    assert signaling.is_connected
    await cloud.send(**cloud.accept(cloud.sent("offer")[0]))
    assert await offer == "session-x"


async def test_sending_on_a_connection_that_closes_is_a_library_error(cloud, signaling):
    """Callers catch the library's errors, not those of the socket below."""
    signaling.set_session_from_push("ring", "tag", "1", BRIDGE)
    closing = asyncio.create_task(signaling._websocket.close())
    await asyncio.sleep(0)
    with pytest.raises(PyBticinoException):
        await signaling.send_terminate("ring")
    await closing


async def test_a_refused_offer_raises_with_the_reason(cloud, signaling):
    """An empty session id left the viewer waiting for ever."""
    refused = {"type": "ack", "error": {"code": 9, "message": "Device unreachable"}}
    cloud.reply = lambda m: {**refused, "correlation_id": m["correlation_id"]}
    with pytest.raises(PyBticinoException, match="Device unreachable"):
        await signaling.send_offer(BRIDGE, "sdp")


async def test_losing_the_connection_fails_a_waiting_offer_at_once(cloud, signaling):
    """Thirty seconds of black screen say less than an error."""
    cloud.reply = lambda m: None
    offer = asyncio.create_task(signaling.send_offer(BRIDGE, "sdp"))
    await asyncio.sleep(0.05)
    await cloud.connections[-1].close()
    with pytest.raises(PyBticinoException, match="closed"):
        await asyncio.wait_for(offer, 1)


async def test_disconnecting_fails_a_waiting_offer(cloud, signaling):
    """The caller gets an error it can handle, not a cancellation."""
    cloud.reply = lambda m: None
    offer = asyncio.create_task(signaling.send_offer(BRIDGE, "sdp"))
    await asyncio.sleep(0.05)
    await signaling.disconnect()
    with pytest.raises(PyBticinoException):
        await asyncio.wait_for(offer, 1)


async def test_a_session_opened_after_the_caller_gave_up_is_closed(cloud, signaling):
    """Its peer slot would stay taken until the device lets go of it."""
    cloud.reply = lambda m: None
    offer = asyncio.create_task(signaling.send_offer(BRIDGE, "sdp", "x"))
    await asyncio.sleep(0.05)
    offer.cancel()
    await cloud.send(**cloud.accept(cloud.sent("offer")[0]))
    (terminate,) = cloud.sent("terminate")
    assert (terminate["session_id"], terminate["tag_id"], terminate["device_id"]) == ("session-x", "tag-x", BRIDGE)


@pytest.mark.parametrize("ack_first", [True, False])
async def test_a_session_opened_just_as_the_caller_gives_up_is_closed(ack_first, cloud, signaling):
    """The ack and the cancellation can meet in one turn of the event loop."""
    cloud.reply = lambda m: None
    offer = asyncio.create_task(signaling.send_offer(BRIDGE, "sdp", "x"))
    await asyncio.sleep(0.05)
    ack = cloud.accept(cloud.sent("offer")[0])
    if not ack_first:
        offer.cancel()
    await signaling._handle_ack(ack)
    if ack_first:
        offer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await offer
    await asyncio.sleep(0.05)
    assert [m["session_id"] for m in cloud.sent("terminate")] == ["session-x"]


async def test_a_refusal_just_as_the_caller_gives_up_closes_no_other_session(cloud, signaling):
    """A refusal names no session, and the other camera's must stay open."""
    await signaling.send_offer(BRIDGE, "sdp", "other")
    cloud.reply = lambda m: None
    offer = asyncio.create_task(signaling.send_offer(BRIDGE, "sdp", "x"))
    await asyncio.sleep(0.05)
    corr = cloud.sent("offer")[-1]["correlation_id"]
    await signaling._handle_ack({"type": "ack", "correlation_id": corr, "error": {"code": 9, "message": "no"}})
    offer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await offer
    await asyncio.sleep(0.05)
    assert cloud.sent("terminate") == []


async def test_each_session_reaches_its_own_handler(cloud, signaling):
    """Two cameras open together must not get each other's messages."""
    a, b = _handler(), _handler()
    await signaling.send_offer(BRIDGE, "sdp", "a", handler=_session_handler(a))
    await signaling.send_offer(BRIDGE, "sdp", "b", handler=_session_handler(b))
    for session in ("session-a", "session-b"):
        await cloud.send(
            session_id=session, data={"type": "answer", "session_description": {"sdp": f"sdp of {session}"}}
        )
        await cloud.send(session_id=session, data={"type": "candidate", "ice_candidate": {"candidate": session}})
    await cloud.send(session_id="session-a", data={"type": "terminate"})
    a.on_answer.assert_awaited_once_with("session-a", "sdp of session-a")
    b.on_answer.assert_awaited_once_with("session-b", "sdp of session-b")
    a.on_candidate.assert_awaited_once_with("session-a", {"candidate": "session-a"})
    a.on_event.assert_awaited_once()
    b.on_event.assert_not_awaited()


async def test_an_answered_call_reaches_its_own_handler(cloud, signaling):
    """The handler given with the answer replaces the client's callbacks."""
    fallback, own = AsyncMock(), _handler()
    signaling._on_event = fallback
    signaling.set_session_from_push("ring", "tag", "1", BRIDGE)
    signaling.set_session_from_push("other", "tag", "2", BRIDGE)
    await signaling.send_answer("sdp", "ring", wait_for_ack=False, handler=_session_handler(own))
    signaling.set_session_from_push("ring", "tag", "1", BRIDGE)  # a copy of the push
    await cloud.send(session_id="ring", data={"type": "terminate"})
    own.on_event.assert_awaited_once()
    fallback.assert_not_awaited()
    await cloud.send(session_id="other", data={"type": "terminate"})
    fallback.assert_awaited_once()


async def test_finished_sessions_are_forgotten(cloud, signaling):
    """A client that runs for months must not keep every call it has seen."""
    for n in range(50):
        signaling.set_session_from_push(f"ring-{n}", "tag", str(n), BRIDGE)
        signaling.mark_session_ended(f"ring-{n}")
    assert len(signaling._sessions) == 1
    await signaling.send_terminate("ring-49")  # its caller may still close it
    await asyncio.sleep(0.05)
    assert len(cloud.sent("terminate")) == 1


async def test_a_session_the_device_ended_is_forgotten(cloud, signaling):
    """The end can arrive on the signaling socket instead of as a push."""
    signaling.set_session_from_push("ended", "tag", "1", BRIDGE)
    await cloud.send(session_id="ended", data={"type": "terminate"})
    signaling.set_session_from_push("next", "tag", "2", BRIDGE)
    assert list(signaling._sessions) == ["next"]


async def test_a_refusal_nobody_waits_for_is_logged(cloud, signaling, caplog):
    """A refused candidate used to leave no trace."""
    await cloud.send(type="ack", correlation_id="7", error={"code": 13, "message": "candidate before answer"})
    assert "candidate before answer" in caplog.text


async def test_a_late_ack_of_a_known_session_opens_no_other_one(cloud, signaling):
    """Closing a live view would hang up the call the ack belongs to."""
    signaling.set_session_from_push("ring", "tag", "1", BRIDGE)
    cloud.reply = lambda m: None
    offer = asyncio.create_task(signaling.send_offer(BRIDGE, "sdp", "x"))
    await asyncio.sleep(0.05)
    await cloud.send(type="ack", session_id="ring", tag_id="tag", correlation_id="1")
    assert not offer.done()
    await cloud.send(**cloud.accept(cloud.sent("offer")[0]))
    assert await offer == "session-x"


async def test_an_offer_given_up_is_forgotten_with_its_connection(cloud, signaling):
    """Its ack can only arrive on the connection it was sent on."""
    cloud.reply = lambda m: None
    offer = asyncio.create_task(signaling.send_offer(BRIDGE, "sdp", "x"))
    await asyncio.sleep(0.05)
    offer.cancel()
    await cloud.connections[-1].close()
    await asyncio.sleep(0.05)
    assert signaling._offered_sessions == {}


async def test_waiting_for_an_ack_inside_a_callback_fails_at_once(cloud, signaling):
    """The callback holds up the listener, which is what would read the ack."""
    raised = []

    async def on_event(*_):
        for wait in (
            signaling.resubscribe(),
            signaling.send_offer(BRIDGE, "sdp"),
            signaling.send_answer("sdp", "ring"),
            signaling.send_player("unmute", "ring"),
        ):
            with pytest.raises(PyBticinoException, match="callback") as err:
                await wait
            raised.append(err.value)

    signaling._on_event = on_event
    signaling.set_session_from_push("ring", "tag", "1", BRIDGE)
    await cloud.send(session_id="ring", data={"type": "terminate"})
    assert len(raised) == 4
    assert signaling.is_connected


async def test_a_connection_that_closes_while_a_callback_runs_is_replaced(cloud, signaling):
    """The listener is busy, so nobody has noticed yet that the server is leaving."""
    busy = asyncio.Event()
    signaling._on_event = lambda *_: busy.wait()
    signaling.set_session_from_push("ring", "tag", "1", BRIDGE)
    await cloud.send(session_id="ring", data={"type": "rescind"})
    asyncio.get_running_loop().call_later(0.5, busy.set)
    closing = asyncio.create_task(cloud.connections[-1].close())
    for _ in range(1000):
        if signaling._websocket.state is not websockets.State.OPEN:
            break
        await asyncio.sleep(0)
    assert signaling._websocket.state is websockets.State.CLOSING
    await signaling.ensure_ready(timeout=1)
    await closing
    assert signaling.is_connected
    assert cloud.open == 1


async def test_an_offer_of_a_dead_connection_fails_with_it(cloud, signaling):
    """It would take the answer to the next offer, when an ack names none."""
    busy = asyncio.Event()
    signaling._on_event = lambda *_: busy.wait()
    signaling.set_session_from_push("ring", "tag", "1", BRIDGE)
    await cloud.send(session_id="ring", data={"type": "rescind"})
    old = cloud.connections[-1]
    cloud.reply = lambda message: None if cloud.connections[-1] is old else Cloud.accept(message)
    offer = asyncio.create_task(signaling.send_offer(BRIDGE, "sdp", "x"))
    await signaling.ensure_ready(timeout=0.1)
    with pytest.raises(PyBticinoException, match="before the ack"):
        await asyncio.wait_for(offer, 0.5)
    busy.set()


async def test_an_ack_of_a_replaced_connection_is_not_for_the_next_offer(cloud, signaling):
    """It waits behind a slow callback, and is read when the new connection is up."""
    busy = asyncio.Event()
    signaling._on_event = lambda *_: busy.wait()
    signaling.set_session_from_push("ring", "tag", "1", BRIDGE)
    await cloud.send(session_id="ring", data={"type": "rescind"})
    await cloud.send(type="ack", session_id="old", tag_id="old", correlation_id=None)
    cloud.reply = lambda message: Cloud.accept(message) if message["action"].lower() == "subscribe" else None
    signaling._is_connected = False
    await signaling.ensure_connected()

    offer = asyncio.create_task(signaling.send_offer(BRIDGE, "sdp", "x"))
    await asyncio.sleep(0.05)
    busy.set()
    await asyncio.sleep(0.05)
    assert not offer.done()
    await cloud.send(type="ack", session_id="new", tag_id="new", correlation_id=None)
    assert await asyncio.wait_for(offer, 1) == "new"


async def test_reconnecting_keeps_a_ringing_call(cloud, signaling):
    """The socket can be closed for a moment before its listener notices."""
    signaling.set_session_from_push("ring", "tag", "1", BRIDGE)
    with patch.object(signaling, "_websocket", SimpleNamespace(state=websockets.State.CLOSED)):
        await signaling.ensure_connected()
        await signaling.send_answer("sdp", "ring", wait_for_ack=False)
    await asyncio.sleep(0.05)
    assert [m["session_id"] for m in cloud.sent("answer")] == ["ring"]


async def test_a_connection_that_only_looks_open_is_replaced_before_use(cloud, signaling):
    """A message whose loss matters must not go out on a dead connection."""
    signaling.set_session_from_push("ring", "tag", "1", BRIDGE)
    silent = cloud.connections[-1]
    accept, cloud.reply = cloud.reply, lambda m: None if len(cloud.connections) == 1 else accept(m)
    await signaling.ensure_ready(timeout=0.05)
    await signaling.send_terminate("ring")
    await asyncio.sleep(0.05)
    assert cloud.connections[-1] is not silent
    assert [m["session_id"] for m in cloud.sent("terminate")] == ["ring"]


async def test_a_refused_subscription_is_not_a_dead_connection(cloud, signaling):
    """The caller learns that the cloud refused, and no second connection opens."""
    cloud.reply = lambda m: {"type": "ack", "correlation_id": 0, "error": {"code": 9, "message": "no"}}
    with pytest.raises(PyBticinoException, match="no"):
        await signaling.ensure_ready()
    assert len(cloud.connections) == 1


@pytest.mark.parametrize("client_name", ["push", "signaling"])
async def test_a_cancelled_disconnect_stays_cancelled(client_name, cloud, auth, push):
    """Whoever is told to stop must not carry on."""
    client = push if client_name == "push" else SignalingClient(auth)
    await client.connect()
    went_on = []

    async def stop():
        await client.disconnect()
        went_on.append(True)

    slow = asyncio.create_task(_slow_to_cancel())
    await asyncio.sleep(0)
    listener, client._listener_task = client._listener_task, slow
    stopping = asyncio.create_task(stop())
    await asyncio.sleep(0.01)
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    assert not went_on
    await asyncio.wait({slow, listener})
    assert cloud.open == 0


@pytest.mark.parametrize("client_name", ["push", "signaling"])
async def test_a_callback_can_disconnect(client_name, cloud, auth):
    """It runs in the listener, which cannot wait for its own end."""
    went_on = asyncio.Event()

    async def stop(*_):
        await client.disconnect()
        went_on.set()

    client = WebsocketClient(auth, stop) if client_name == "push" else SignalingClient(auth, on_event=stop)
    await client.connect()
    listener = client._listener_task
    if client_name == "signaling":
        client.set_session_from_push("ring", "tag", "1", BRIDGE)
    await cloud.send(session_id="ring", data={"type": "terminate"})
    await asyncio.wait_for(went_on.wait(), 1)
    await asyncio.wait({listener}, timeout=1)
    assert listener.done()
    assert cloud.open == 0


async def _slow_to_cancel():
    try:
        await asyncio.sleep(60)
    except asyncio.CancelledError:
        await asyncio.sleep(0.05)
        raise


async def test_run_forever_reports_a_wrong_password(cloud, auth, push):
    """Trying it again every 30 seconds helps nobody, and may lock the account."""
    auth.get_access_token.side_effect = AuthError("wrong password")
    with pytest.raises(AuthError):
        await asyncio.wait_for(push.run_forever(reconnect_delay=0), 1)


async def test_connect_leaves_a_running_loop_alone(cloud, push):
    """It used to replace the connection, and the loop took that for a stop."""
    loop = asyncio.create_task(push.run_forever(reconnect_delay=3600))
    await asyncio.sleep(0.05)
    with pytest.raises(PyBticinoException, match="run_forever"):
        await push.connect()
    assert (len(cloud.connections), cloud.open, loop.done()) == (1, 1, False)
    await push.disconnect()
    await loop


async def test_a_loop_started_again_at_once_is_the_only_one(cloud, push):
    """Two loops would close each other's connection, for ever."""
    first = asyncio.create_task(push.run_forever(reconnect_delay=3600))
    await asyncio.sleep(0.05)
    await cloud.connections[-1].close()  # now it waits to reconnect
    await asyncio.sleep(0.05)

    async def restart():
        await push.disconnect()
        await push.run_forever(reconnect_delay=3600)

    second = asyncio.create_task(restart())
    await asyncio.sleep(0.05)
    assert first.done()
    assert not second.done()
    assert (len(cloud.connections), cloud.open) == (2, 1)
    await push.disconnect()
    await second


async def test_a_refusal_of_another_message_does_not_complete_a_subscription(cloud, signaling):
    """The connection would look alive without the token having been accepted."""
    cloud.reply = lambda m: None
    subscribing = asyncio.create_task(signaling.resubscribe())
    await asyncio.sleep(0.05)
    await cloud.send(type="ack", correlation_id="7", error={"code": 13, "message": "candidate before answer"})
    assert not subscribing.done()
    await cloud.send(type="ack", status="ok", correlation_id=0)
    await subscribing


async def test_an_offer_refused_by_name_opens_no_session(cloud, signaling):
    """Closing it would send the device a session that never was."""
    refused = {"type": "ack", "session_id": "no-session", "error": {"code": 9, "message": "busy"}}
    cloud.reply = lambda m: {**refused, "correlation_id": m["correlation_id"]}
    with pytest.raises(PyBticinoException, match="busy"):
        await signaling.send_offer(BRIDGE, "sdp")
    assert signaling._sessions == {}


async def test_an_ack_for_another_message_does_not_complete_an_answer(cloud, signaling):
    """Candidates sent before the device accepted the answer are refused."""
    signaling.set_session_from_push("ring", "tag", "1", BRIDGE)
    cloud.reply = lambda m: None
    answer = asyncio.create_task(signaling.send_answer("sdp", "ring"))
    await asyncio.sleep(0.05)
    await cloud.send(type="ack", session_id="ring", tag_id="tag", correlation_id="2")
    assert not answer.done()
    await cloud.send(type="ack", session_id="ring", tag_id="tag", correlation_id="1")
    assert (await answer)["correlation_id"] == "1"


async def test_a_silent_server_is_named_as_the_cause(cloud, auth):
    """ "Signaling connection failed: " and nothing more helps nobody."""
    with (
        patch("pybticino.signaling.open_websocket", AsyncMock(side_effect=TimeoutError())),
        pytest.raises(PyBticinoException, match="TimeoutError"),
    ):
        await SignalingClient(auth).connect()


async def test_the_photo_links_in_a_push_are_not_logged(cloud, push, caplog):
    """They open without a login, and debug logs end up in public issues."""
    caplog.set_level("DEBUG", logger="pybticino")
    await push.connect()
    link = "https://blob.example.com/a.jpg?sig=secret"
    await cloud.send(push_type="BNC1-incoming_call", extra_params={"snapshot_url": link})
    assert push.received[0]["extra_params"]["snapshot_url"] == link
    assert "blob.example.com/a.jpg" in caplog.text
    assert "secret" not in caplog.text


def test_keepalive_skips_what_the_system_lacks():
    """The option names differ between Linux and macOS."""
    from pybticino import _connection

    sock = MagicMock()
    with patch.object(_connection, "socket", SimpleNamespace(SOL_SOCKET=1, SO_KEEPALIVE=9, IPPROTO_TCP=6)):
        _connection._enable_keepalive(sock)
    sock.setsockopt.assert_called_once_with(1, 9, 1)


# Sessions that a client which stopped has left open on the device.

RING = ("ring", "tag-ring", "1", BRIDGE)


@pytest.fixture
async def start(cloud, auth):
    """Return a function that starts a client from what the last one has stored."""
    stored, clients = [], []

    async def start(**options):
        def store(sessions):
            start.writes += 1
            stored[:] = json.loads(json.dumps(sessions))

        client = SignalingClient(auth, open_sessions=list(stored), on_sessions_changed=store, **options)
        clients.append(client)
        await client.connect()
        await asyncio.sleep(0.05)
        return client

    start.stored, start.writes = stored, 0
    yield start
    for client in clients:
        await client.disconnect()


def _ids(messages):
    return [m["session_id"] for m in messages]


async def test_the_next_start_closes_a_live_view_left_open(cloud, start):
    """Its peer slot stays taken otherwise, and the device has very few."""
    await (await start()).send_offer(BRIDGE, "sdp", "x")
    assert cloud.sent("terminate") == []

    await start()

    (terminate,) = cloud.sent("terminate")
    assert (terminate["session_id"], terminate["tag_id"], terminate["device_id"]) == ("session-x", "tag-x", BRIDGE)
    assert start.stored == []


async def test_the_next_start_closes_an_answered_call(cloud, start):
    """Also when the push of the ring comes again after the answer."""
    client = await start()
    client.set_session_from_push(*RING)
    cloud.reply = lambda m: {"type": "ack", "status": "ok", "correlation_id": m["correlation_id"]}
    await client.send_answer("sdp", "ring")
    client.set_session_from_push(*RING)
    cloud.reply = cloud.accept

    await start()

    assert _ids(cloud.sent("terminate")) == ["ring"]


@pytest.mark.parametrize("answer", ["none", "refused", "unconfirmed", "not waited for"])
async def test_a_call_that_may_be_someone_elses_is_left_alone(answer, cloud, start):
    """Somebody could be talking on the indoor unit or on a phone."""
    client = await start()
    client.set_session_from_push(*RING)
    if answer == "refused":
        cloud.reply = lambda m: {"type": "ack", "correlation_id": m["correlation_id"], "error": REFUSED_TOKEN}
        assert (await client.send_answer("sdp", "ring"))["error"]
    elif answer == "unconfirmed":
        with pytest.raises(PyBticinoException, match="Timeout"):
            await client.send_answer("sdp", "ring", timeout=0.01)
    elif answer == "not waited for":
        await client.send_answer("sdp", "ring", wait_for_ack=False)
    cloud.reply = cloud.accept

    await start()

    assert cloud.sent("terminate") == []


@pytest.mark.parametrize("end", ["terminate", "push", "socket"])
async def test_a_session_that_has_ended_is_not_closed_again(end, cloud, start):
    """After a rescind it belongs to whoever has taken the call."""
    client = await start()
    await client.send_offer(BRIDGE, "sdp", "x")
    if end == "terminate":
        await client.send_terminate("session-x")
    elif end == "push":
        client.mark_session_ended("session-x")
    else:
        await cloud.send(session_id="session-x", data={"type": "rescind"})
    assert start.stored == []


async def test_only_the_sessions_still_open_are_stored(cloud, start):
    """One entry per camera, and one write per change."""
    client = await start()
    await client.send_offer(BRIDGE, "sdp", "a")
    await client.send_offer(BRIDGE, "sdp", "b")
    client.set_session_from_push(*RING)
    await client.send_terminate("session-a")
    assert _ids(start.stored) == ["session-b"]
    assert start.writes == 3


async def test_an_old_session_is_forgotten(cloud, start):
    """The device has given its slot back by itself."""
    old = {"session_id": "old", "tag_id": "tag", "device_id": BRIDGE, "opened": time.time() - 301}
    start.stored.append(old)
    await start()
    assert cloud.sent("terminate") == []
    assert start.stored == []


async def test_a_new_connection_keeps_the_sessions_in_use(cloud, start):
    """The live view goes on while the signaling reconnects."""
    client = await start()
    await client.send_offer(BRIDGE, "sdp", "x")
    await cloud.connections[-1].close()
    await asyncio.sleep(0.05)
    await client.ensure_connected()
    await asyncio.sleep(0.05)
    assert cloud.sent("terminate") == []
    assert _ids(start.stored) == ["session-x"]


async def test_connecting_again_closes_what_a_disconnect_left_open(cloud, start):
    """The client has forgotten the session, but the device has not."""
    client = await start()
    await client.send_offer(BRIDGE, "sdp", "x")
    await client.disconnect()
    assert _ids(start.stored) == ["session-x"]
    await client.connect()
    await asyncio.sleep(0.05)
    assert _ids(cloud.sent("terminate")) == ["session-x"]
    assert start.stored == []


async def test_a_session_that_could_not_be_closed_is_tried_again(cloud, start):
    """The connection can go down in the middle of it."""
    await (await start()).send_offer(BRIDGE, "sdp", "x")
    with patch.object(SignalingClient, "_send", AsyncMock(side_effect=PyBticinoException("closed"))):
        await start()
    assert _ids(start.stored) == ["session-x"]
    await start()
    assert _ids(cloud.sent("terminate")) == ["session-x"]
    assert start.stored == []


async def test_a_live_view_nobody_waits_for_is_closed_later(cloud, start):
    """The offer was given up, its ack came, and the terminate did not get out."""
    client = await start()
    cloud.reply = lambda m: None
    offer = asyncio.create_task(client.send_offer(BRIDGE, "sdp", "x"))
    await asyncio.sleep(0.05)
    offer.cancel()
    with patch.object(client, "_send", AsyncMock(side_effect=PyBticinoException("closed"))):
        await cloud.send(**Cloud.accept(cloud.sent("offer")[0]))
    cloud.reply = cloud.accept
    await start()
    assert _ids(cloud.sent("terminate")) == ["session-x"]


async def test_the_reply_for_a_session_already_gone_is_no_warning(cloud, start, caplog):
    """It is what a terminate gets when the device was quicker."""
    await start()
    await cloud.send(type="ack", correlation_id="7", error={"code": 21, "message": "Nil session"})
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
