"""The two WebSocket clients against a real local server."""

import asyncio
import json
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import websockets
from websockets.asyncio.server import serve

from pybticino import ApiError, AuthHandler, PyBticinoException, SessionHandler, SignalingClient, WebsocketClient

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


@pytest.mark.parametrize("client_name", ["push", "signaling"])
async def test_a_token_refused_twice_is_a_401_and_leaves_nothing_open(client_name, cloud, auth, push):
    """The caller learns that it is the token, not the connection."""
    client = push if client_name == "push" else SignalingClient(auth)
    cloud.reply = lambda m: {"error": REFUSED_TOKEN}
    with pytest.raises(ApiError) as err:
        await client.connect()
    assert err.value.token_rejected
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


async def test_a_refusal_nobody_waits_for_is_logged(cloud, signaling, caplog):
    """A refused candidate used to leave no trace."""
    await cloud.send(type="ack", correlation_id="7", error={"code": 13, "message": "candidate before answer"})
    assert "candidate before answer" in caplog.text


def test_keepalive_skips_what_the_system_lacks():
    """The option names differ between Linux and macOS."""
    from pybticino import _connection

    sock = MagicMock()
    with patch.object(_connection, "socket", SimpleNamespace(SOL_SOCKET=1, SO_KEEPALIVE=9, IPPROTO_TCP=6)):
        _connection._enable_keepalive(sock)
    sock.setsockopt.assert_called_once_with(1, 9, 1)
