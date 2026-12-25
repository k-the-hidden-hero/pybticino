"""Tests for the SignalingClient WebRTC signaling."""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from pybticino.exceptions import PyBticinoException
from pybticino.persistence import PersistedSession
from pybticino.signaling import SignalingClient

from .conftest import MOCK_ACCESS_TOKEN, MOCK_BRIDGE_ID


@pytest.fixture
def mock_auth_handler():
    """Create a mock auth handler that returns a token."""
    handler = AsyncMock()
    handler.get_access_token = AsyncMock(return_value=MOCK_ACCESS_TOKEN)
    return handler


@pytest.fixture
def signaling_client(mock_auth_handler):
    """Create a SignalingClient with mocked auth."""
    return SignalingClient(
        auth_handler=mock_auth_handler,
        on_answer=AsyncMock(),
        on_candidate=AsyncMock(),
        on_event=AsyncMock(),
    )


class TestSignalingMessages:
    """Test that signaling messages have the correct format."""

    async def test_send_offer_message_format(self, signaling_client):
        """send_offer should produce the correct RTC offer message."""
        sent_messages = []

        async def mock_send(msg):
            sent_messages.append(msg)

        signaling_client._send = mock_send
        signaling_client._is_connected = True
        signaling_client._websocket = MagicMock()

        # Set up a fake ack response
        async def fake_send_offer():
            return await signaling_client.send_offer(
                device_id=MOCK_BRIDGE_ID,
                sdp="v=0\r\nfake sdp",
                module_id="ext-unit-123",
            )

        task = asyncio.create_task(fake_send_offer())

        # Give send_offer a chance to send and create the pending ack
        await asyncio.sleep(0.01)

        # Resolve the pending ack
        for fut in signaling_client._pending_acks.values():
            if not fut.done():
                fut.set_result({"session_id": "sess-123", "tag_id": "tag-abc"})

        session_id = await task

        assert session_id == "sess-123"
        assert len(sent_messages) == 1

        msg = sent_messages[0]
        assert msg["action"] == "rtc"
        assert msg["data"]["type"] == "offer"
        assert msg["data"]["session_description"]["type"] == "call"
        assert msg["data"]["session_description"]["sdp"] == "v=0\r\nfake sdp"
        assert msg["data"]["session_description"]["module_id"] == "ext-unit-123"
        assert msg["device_id"] == MOCK_BRIDGE_ID

    async def test_send_answer_message_format(self, signaling_client):
        """send_answer should use the stored session state."""
        sent_messages = []

        async def mock_send(msg):
            sent_messages.append(msg)

        signaling_client._send = mock_send
        signaling_client._session_id = "sess-123"
        signaling_client._tag_id = "tag-abc"
        signaling_client._device_id = MOCK_BRIDGE_ID
        signaling_client._correlation_id = "corr-456"

        await signaling_client.send_answer(sdp="v=0\r\nanswer sdp", wait_for_ack=False)

        assert len(sent_messages) == 1
        msg = sent_messages[0]
        assert msg["action"] == "rtc"
        assert msg["data"]["type"] == "answer"
        assert msg["data"]["session_description"]["sdp"] == "v=0\r\nanswer sdp"
        assert msg["session_id"] == "sess-123"
        assert msg["tag_id"] == "tag-abc"
        assert msg["device_id"] == MOCK_BRIDGE_ID
        assert msg["correlation_id"] == "corr-456"

    async def test_send_answer_returns_its_own_ack(self, signaling_client):
        """The answer should complete on its own ack, not on one that precedes it."""
        signaling_client._send = AsyncMock()
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id="corr-456",
            device_id=MOCK_BRIDGE_ID,
        )

        async def feed_acks():
            # The resubscribe sent before every answer is acked first, 3 ms
            # earlier in the field. It is not the answer's ack.
            await signaling_client._handle_ack({"type": "ack", "correlation_id": 0})
            await signaling_client._handle_ack({"type": "ack", "correlation_id": "corr-456", "session_id": "sess-123"})

        feeder = asyncio.create_task(feed_acks())
        ack = await signaling_client.send_answer(sdp="v=0\r\nanswer sdp", timeout=1)
        await feeder

        assert ack["correlation_id"] == "corr-456"
        assert not signaling_client._pending_answer_acks

    async def test_send_answer_ack_keeps_the_session_addressable(self, signaling_client):
        """An answer's ack should not overwrite the session it belongs to."""
        signaling_client._send = AsyncMock()
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id="corr-456",
            device_id=MOCK_BRIDGE_ID,
        )

        async def feed_ack():
            # The ack of an answer carries no tag_id and no device_id.
            await signaling_client._handle_ack({"type": "ack", "correlation_id": "corr-456", "session_id": "sess-123"})

        feeder = asyncio.create_task(feed_ack())
        await signaling_client.send_answer(sdp="v=0\r\nanswer sdp", timeout=1)
        await feeder

        session = signaling_client._sessions["sess-123"]
        assert session.tag_id == "tag-abc"
        assert session.device_id == MOCK_BRIDGE_ID

    async def test_send_answer_returns_a_refused_ack(self, signaling_client):
        """A refused answer should be returned, so the caller can recover."""
        signaling_client._send = AsyncMock()
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id="corr-456",
            device_id=MOCK_BRIDGE_ID,
        )
        error = {"code": 2, "message": "Invalid access_token"}

        async def feed_ack():
            await signaling_client._handle_ack({"type": "ack", "correlation_id": "corr-456", "error": error})

        feeder = asyncio.create_task(feed_ack())
        ack = await signaling_client.send_answer(sdp="v=0\r\nanswer sdp", timeout=1)
        await feeder

        assert ack["error"] == error

    async def test_send_answer_times_out_without_an_ack(self, signaling_client):
        """An answer nobody acks should fail rather than wait forever."""
        signaling_client._send = AsyncMock()
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id="corr-456",
            device_id=MOCK_BRIDGE_ID,
        )

        with pytest.raises(PyBticinoException, match="Timeout"):
            await signaling_client.send_answer(sdp="v=0\r\nanswer sdp", timeout=0.01)

        assert not signaling_client._pending_answer_acks

    async def test_send_answer_without_waiting(self, signaling_client):
        """wait_for_ack=False should keep the previous fire-and-forget behaviour."""
        signaling_client._send = AsyncMock()
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id="corr-456",
            device_id=MOCK_BRIDGE_ID,
        )

        ack = await signaling_client.send_answer(sdp="v=0\r\nanswer sdp", wait_for_ack=False)

        assert ack is None
        assert not signaling_client._pending_answer_acks
        signaling_client._send.assert_awaited_once()

    async def test_answer_ack_does_not_complete_a_pending_offer(self, signaling_client):
        """An offer waiting on the same socket should not take the answer's ack."""
        signaling_client._send = AsyncMock()
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id="corr-456",
            device_id=MOCK_BRIDGE_ID,
        )
        offer_future = asyncio.get_running_loop().create_future()
        signaling_client._pending_acks["corr-999"] = offer_future

        async def feed_ack():
            await signaling_client._handle_ack({"type": "ack", "correlation_id": "corr-456", "session_id": "sess-123"})

        feeder = asyncio.create_task(feed_ack())
        await signaling_client.send_answer(sdp="v=0\r\nanswer sdp", timeout=1)
        await feeder

        assert not offer_future.done()

    async def test_terminate_fails_a_pending_answer_instead_of_completing_it(self, signaling_client):
        """A terminate's ack echoes the session's correlation id; it must not ack the answer."""
        signaling_client._send = AsyncMock()
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id="corr-456",
            device_id=MOCK_BRIDGE_ID,
        )

        answer = asyncio.create_task(signaling_client.send_answer(sdp="v=0\r\nanswer sdp", timeout=1))
        await asyncio.sleep(0)
        await signaling_client.send_terminate("sess-123")
        await signaling_client._handle_ack({"type": "ack", "correlation_id": "corr-456"})

        with pytest.raises(PyBticinoException, match="terminated"):
            await answer
        assert not signaling_client._pending_answer_acks

    @pytest.mark.parametrize("correlation_id", ["", None])
    async def test_send_answer_without_correlation_id_does_not_wait(self, signaling_client, correlation_id):
        """With nothing to match an ack on, the answer returns at once."""
        signaling_client._send = AsyncMock()
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id=correlation_id,
            device_id=MOCK_BRIDGE_ID,
        )

        ack = await asyncio.wait_for(signaling_client.send_answer(sdp="v=0\r\nanswer sdp", timeout=5), timeout=0.5)

        assert ack is None
        assert not signaling_client._pending_answer_acks

    async def test_cancelled_answer_leaves_nothing_pending(self, signaling_client):
        """A caller cancelled while waiting should not leave its future behind."""
        signaling_client._send = AsyncMock()
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id="corr-456",
            device_id=MOCK_BRIDGE_ID,
        )

        answer = asyncio.create_task(signaling_client.send_answer(sdp="v=0\r\nanswer sdp", timeout=5))
        await asyncio.sleep(0)
        assert signaling_client._pending_answer_acks
        answer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await answer

        assert not signaling_client._pending_answer_acks

    async def test_second_answer_to_a_waiting_session_is_refused(self, signaling_client):
        """Two answers would share one correlation id; the second is refused, the first still completes."""
        signaling_client._send = AsyncMock()
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id="corr-456",
            device_id=MOCK_BRIDGE_ID,
        )

        first = asyncio.create_task(signaling_client.send_answer(sdp="v=0\r\nanswer sdp", timeout=1))
        await asyncio.sleep(0)
        with pytest.raises(PyBticinoException, match="already waiting"):
            await signaling_client.send_answer(sdp="v=0\r\nanswer sdp", timeout=1)
        signaling_client._send.assert_awaited_once()

        await signaling_client._handle_ack({"type": "ack", "correlation_id": "corr-456"})
        assert (await first)["correlation_id"] == "corr-456"

    async def test_server_closing_the_socket_fails_a_pending_answer(self, signaling_client):
        """When the listener ends, a waiting answer fails at once instead of timing out."""
        signaling_client._send = AsyncMock()
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id="corr-456",
            device_id=MOCK_BRIDGE_ID,
        )
        closed = asyncio.Event()

        class ClosingSocket:
            def __aiter__(self):
                return self

            async def __anext__(self):
                await closed.wait()
                raise StopAsyncIteration

        signaling_client._websocket = ClosingSocket()
        listener = asyncio.create_task(signaling_client._listen())
        answer = asyncio.create_task(signaling_client.send_answer(sdp="v=0\r\nanswer sdp", timeout=5))
        await asyncio.sleep(0)
        closed.set()
        await listener

        with pytest.raises(PyBticinoException, match="closed"):
            await asyncio.wait_for(answer, timeout=0.5)
        assert not signaling_client._pending_answer_acks

    async def test_send_player_message_format(self, signaling_client):
        """send_player should address the session with an id of its own."""
        sent_messages = []

        async def mock_send(msg):
            sent_messages.append(msg)

        signaling_client._send = mock_send
        signaling_client._session_id = "sess-123"
        signaling_client._tag_id = "tag-abc"
        signaling_client._device_id = MOCK_BRIDGE_ID
        signaling_client._correlation_id = "corr-456"

        await signaling_client.send_player("unmute", wait_for_ack=False)

        assert len(sent_messages) == 1
        msg = sent_messages[0]
        assert msg["action"] == "rtc"
        assert msg["data"] == {"type": "player", "value": "unmute"}
        assert msg["session_id"] == "sess-123"
        assert msg["tag_id"] == "tag-abc"
        assert msg["device_id"] == MOCK_BRIDGE_ID
        # The command is not part of the answer it follows, so it carries its
        # own correlation id, as the official app's answer button does.
        assert msg["correlation_id"] != "corr-456"

    async def test_send_player_names_one_of_several_sessions(self, signaling_client):
        """send_player should address the session it is given, not the latest."""
        sent_messages = []

        async def mock_send(msg):
            sent_messages.append(msg)

        signaling_client._send = mock_send
        signaling_client.set_session_from_push(
            session_id="sess-old",
            tag_id="tag-old",
            correlation_id="corr-old",
            device_id=MOCK_BRIDGE_ID,
        )
        signaling_client.set_session_from_push(
            session_id="sess-new",
            tag_id="tag-new",
            correlation_id="corr-new",
            device_id=MOCK_BRIDGE_ID,
        )

        await signaling_client.send_player("unmute", session_id="sess-old", wait_for_ack=False)

        msg = sent_messages[0]
        assert msg["session_id"] == "sess-old"
        assert msg["tag_id"] == "tag-old"

    async def test_send_player_without_session_raises(self, signaling_client):
        """send_player should refuse when there is no session to address."""
        signaling_client._send = AsyncMock()

        with pytest.raises(PyBticinoException):
            await signaling_client.send_player("unmute")

    async def _player_setup(self, signaling_client):
        sent = []

        async def mock_send(msg):
            sent.append(msg)

        signaling_client._send = mock_send
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id="corr-456",
            device_id=MOCK_BRIDGE_ID,
        )
        return sent

    async def test_send_player_returns_its_own_ack(self, signaling_client):
        """The ack is matched on the command's own id and does not touch an offer waiting."""
        sent = await self._player_setup(signaling_client)
        offer_future = asyncio.get_running_loop().create_future()
        signaling_client._pending_acks["corr-999"] = offer_future

        async def feed_ack():
            await asyncio.sleep(0)
            # An ack that carries a session id would be taken for the offer's by
            # the session-id fallback, if the player command were not tracked.
            await signaling_client._handle_ack(
                {"type": "ack", "correlation_id": sent[0]["correlation_id"], "session_id": "sess-123"}
            )

        feeder = asyncio.create_task(feed_ack())
        ack = await signaling_client.send_player("unmute", timeout=1)
        await feeder

        assert ack["correlation_id"] == sent[0]["correlation_id"]
        assert not offer_future.done()
        assert not signaling_client._pending_player_acks

    async def test_send_player_returns_a_refused_ack_and_allows_a_retry(self, signaling_client):
        """A refused unmute did not toggle anything, so it may be sent again."""
        sent = await self._player_setup(signaling_client)

        async def feed_ack():
            await asyncio.sleep(0)
            await signaling_client._handle_ack(
                {"type": "ack", "correlation_id": sent[0]["correlation_id"], "error": {"code": 2}}
            )

        feeder = asyncio.create_task(feed_ack())
        ack = await signaling_client.send_player("unmute", timeout=1)
        await feeder
        assert ack["error"] == {"code": 2}

        await signaling_client.send_player("unmute", wait_for_ack=False)
        assert len(sent) == 2

    async def test_second_unmute_on_a_session_is_refused(self, signaling_client):
        """unmute toggles, so the library sends it once per session."""
        sent = await self._player_setup(signaling_client)

        await signaling_client.send_player("unmute", wait_for_ack=False)
        with pytest.raises(PyBticinoException, match="already unmuted"):
            await signaling_client.send_player("unmute", wait_for_ack=False)

        assert len(sent) == 1

    async def test_unmute_is_allowed_again_on_a_new_session(self, signaling_client):
        """The once-only rule is per session, and ends with the session."""
        sent = await self._player_setup(signaling_client)
        await signaling_client.send_player("unmute", wait_for_ack=False)

        await signaling_client.send_terminate("sess-123")
        signaling_client.set_session_from_push(
            session_id="sess-123",
            tag_id="tag-abc",
            correlation_id="corr-456",
            device_id=MOCK_BRIDGE_ID,
        )
        await signaling_client.send_player("unmute", wait_for_ack=False)

        assert [m["data"].get("value") for m in sent if m["data"]["type"] == "player"] == ["unmute", "unmute"]

    async def test_unmute_without_an_ack_keeps_the_mark(self, signaling_client):
        """After a timeout the command may have reached the device, so no second unmute."""
        await self._player_setup(signaling_client)

        with pytest.raises(PyBticinoException, match="Timeout"):
            await signaling_client.send_player("unmute", timeout=0.01)
        assert not signaling_client._pending_player_acks

        with pytest.raises(PyBticinoException, match="already unmuted"):
            await signaling_client.send_player("unmute", wait_for_ack=False)

    async def test_disconnect_fails_a_pending_player_command(self, signaling_client):
        """A closed socket releases a waiting player command at once."""
        await self._player_setup(signaling_client)

        pending = asyncio.create_task(signaling_client.send_player("unmute", timeout=5))
        await asyncio.sleep(0)
        signaling_client._fail_pending_answers("socket closed")

        with pytest.raises(PyBticinoException, match="socket closed"):
            await asyncio.wait_for(pending, timeout=0.5)

    async def test_send_candidate_message_format(self, signaling_client):
        """send_candidate should format ICE candidate correctly."""
        sent_messages = []

        async def mock_send(msg):
            sent_messages.append(msg)

        signaling_client._send = mock_send
        signaling_client._session_id = "sess-123"
        signaling_client._tag_id = "tag-abc"
        signaling_client._device_id = MOCK_BRIDGE_ID
        signaling_client._correlation_id = "corr-456"

        await signaling_client.send_candidate(
            candidate="candidate:1 1 UDP 2122260223 192.168.1.1 12345 typ host",
            sdp_m_line_index=0,
        )

        msg = sent_messages[0]
        assert msg["action"] == "rtc"
        assert msg["data"]["type"] == "candidate"
        assert msg["data"]["ice_candidate"]["sdp_m_line_index"] == 0
        assert "192.168.1.1" in msg["data"]["ice_candidate"]["candidate"]

    async def test_send_terminate_message_format(self, signaling_client):
        """send_terminate should clear session state."""
        sent_messages = []

        async def mock_send(msg):
            sent_messages.append(msg)

        signaling_client._send = mock_send
        signaling_client._session_id = "sess-123"
        signaling_client._tag_id = "tag-abc"
        signaling_client._device_id = MOCK_BRIDGE_ID
        signaling_client._correlation_id = "corr-456"

        await signaling_client.send_terminate()

        msg = sent_messages[0]
        assert msg["action"] == "rtc"
        assert msg["data"]["type"] == "terminate"
        assert msg["session_id"] == "sess-123"

        # Session should be cleared after terminate
        assert signaling_client._session_id is None
        assert signaling_client._tag_id is None

    async def test_send_answer_without_session_raises(self, signaling_client):
        """send_answer without an active session should raise."""
        with pytest.raises(PyBticinoException, match="No active session"):
            await signaling_client.send_answer(sdp="fake")

    async def test_send_candidate_without_session_raises(self, signaling_client):
        """send_candidate without an active session should raise."""
        with pytest.raises(PyBticinoException, match="No active session"):
            await signaling_client.send_candidate(candidate="fake", sdp_m_line_index=0)


class TestSessionFromPush:
    """Test set_session_from_push for incoming calls."""

    async def test_set_session_from_push(self, signaling_client):
        """set_session_from_push should store all session fields."""
        signaling_client.set_session_from_push(
            session_id="push-sess-789",
            tag_id="push-tag-xyz",
            correlation_id="push-corr-123",
            device_id=MOCK_BRIDGE_ID,
        )

        assert signaling_client._session_id == "push-sess-789"
        assert signaling_client._tag_id == "push-tag-xyz"
        assert signaling_client._correlation_id == "push-corr-123"
        assert signaling_client._device_id == MOCK_BRIDGE_ID

    async def test_can_send_answer_after_push_session(self, signaling_client):
        """After set_session_from_push, send_answer should work."""
        sent_messages = []

        async def mock_send(msg):
            sent_messages.append(msg)

        signaling_client._send = mock_send
        signaling_client.set_session_from_push(
            session_id="push-sess",
            tag_id="push-tag",
            correlation_id="push-corr",
            device_id=MOCK_BRIDGE_ID,
        )

        await signaling_client.send_answer(sdp="answer-sdp", wait_for_ack=False)

        assert len(sent_messages) == 1
        assert sent_messages[0]["session_id"] == "push-sess"


class TestMessageHandling:
    """Test incoming message routing."""

    async def test_handle_answer_message(self, signaling_client):
        """An incoming answer message should invoke on_answer callback."""
        message = {
            "session_id": "sess-123",
            "data": {
                "type": "answer",
                "session_description": {
                    "type": "call",
                    "sdp": "v=0\r\nremote answer",
                },
            },
        }

        signaling_client._session_id = "sess-123"
        await signaling_client._handle_message(message)

        signaling_client._on_answer.assert_called_once_with("sess-123", "v=0\r\nremote answer")

    async def test_handle_candidate_message(self, signaling_client):
        """An incoming candidate message should invoke on_candidate callback."""
        message = {
            "session_id": "sess-123",
            "data": {
                "type": "candidate",
                "ice_candidate": {
                    "sdp_m_line_index": 0,
                    "candidate": "candidate:1 1 UDP 2122260223 10.0.0.1 5000 typ host",
                },
            },
        }

        signaling_client._session_id = "sess-123"
        await signaling_client._handle_message(message)

        signaling_client._on_candidate.assert_called_once()
        call_args = signaling_client._on_candidate.call_args
        assert call_args[0][0] == "sess-123"
        assert "candidate" in call_args[0][1]

    async def test_handle_terminate_message(self, signaling_client):
        """An incoming terminate message should invoke on_event callback."""
        message = {
            "session_id": "sess-123",
            "data": {"type": "terminate"},
        }

        signaling_client._session_id = "sess-123"
        await signaling_client._handle_message(message)

        signaling_client._on_event.assert_called_once_with("sess-123", "terminate", message)

    async def test_handle_ack_message(self, signaling_client):
        """An ack message (type=ack with session_id + tag_id) should set session state."""
        ack = {
            "type": "ack",
            "session_id": "new-sess",
            "tag_id": "new-tag",
            "status": "ok",
            "correlation_id": "123",
        }

        await signaling_client._handle_message(ack)

        assert signaling_client._session_id == "new-sess"
        assert signaling_client._tag_id == "new-tag"

    async def test_subscribe_message_format(self, signaling_client):
        """Subscribe should use app_security and version 1.0."""
        sent_raw = []
        mock_ws = AsyncMock()
        mock_ws.send = AsyncMock(side_effect=lambda m: sent_raw.append(m))
        mock_ws.recv = AsyncMock(return_value=json.dumps({"status": "ok"}))

        signaling_client._websocket = mock_ws

        await signaling_client._subscribe()

        assert len(sent_raw) == 1
        subscribe = json.loads(sent_raw[0])
        assert subscribe["action"] == "subscribe"
        assert subscribe["app_type"] == "app_security"
        assert subscribe["version"] == "1.0"
        assert subscribe["access_token"] == MOCK_ACCESS_TOKEN


def _capture_sends(client):
    """Replace _send with a recorder and mark the client connected."""
    sent = []

    async def mock_send(msg):
        sent.append(msg)

    client._send = mock_send
    client._is_connected = True
    client._websocket = MagicMock()
    return sent


async def _start_offer(client, device_id=MOCK_BRIDGE_ID, module_id="ext-unit-123"):
    """Start send_offer in a task and wait until its message is on the wire."""
    task = asyncio.create_task(client.send_offer(device_id=device_id, sdp="v=0\r\nfake", module_id=module_id))
    await asyncio.sleep(0.01)
    return task


class TestOfferAckCorrelation:
    """An offer must complete on its own ack, not on whatever ack comes first (#105 downstream)."""

    async def test_subscribe_ack_does_not_complete_a_pending_offer(self, signaling_client):
        """A resubscribe ack carries no session; it must not be taken for the offer's ack."""
        _capture_sends(signaling_client)
        task = await _start_offer(signaling_client)

        await signaling_client._handle_message({"type": "ack", "status": "ok", "correlation_id": 0})
        await asyncio.sleep(0)
        assert not task.done()

        await signaling_client._handle_message(
            {"type": "ack", "status": "ok", "session_id": "real-sess", "tag_id": "real-tag"}
        )
        assert await task == "real-sess"

    async def test_ack_with_matching_correlation_id_completes_that_offer(self, signaling_client):
        """With two offers pending, an ack naming a correlation id completes that offer only."""
        sent = _capture_sends(signaling_client)
        first = await _start_offer(signaling_client, module_id="unit-1")
        second = await _start_offer(signaling_client, module_id="unit-2")
        second_corr = sent[1]["correlation_id"]

        await signaling_client._handle_message(
            {"type": "ack", "status": "ok", "session_id": "sess-2", "tag_id": "tag-2", "correlation_id": second_corr}
        )
        assert await second == "sess-2"
        assert not first.done()

        await signaling_client._handle_message(
            {"type": "ack", "status": "ok", "session_id": "sess-1", "tag_id": "tag-1"}
        )
        assert await first == "sess-1"


class TestPerSessionState:
    """Each session keeps its own tag, correlation id and device (pybticino#28)."""

    async def _open(self, client, session_id, tag_id, device_id=MOCK_BRIDGE_ID):
        sent = _capture_sends(client) if not hasattr(client, "_test_sent") else client._test_sent
        client._test_sent = sent
        task = await _start_offer(client, device_id=device_id)
        corr = sent[-1]["correlation_id"]
        await client._handle_message({"type": "ack", "status": "ok", "session_id": session_id, "tag_id": tag_id})
        await task
        return corr

    async def test_terminate_targets_the_named_session_after_a_newer_offer(self, signaling_client):
        """Terminating an older session uses its own fields and leaves the newer one intact."""
        old_corr = await self._open(signaling_client, "old-sess", "old-tag")
        new_corr = await self._open(signaling_client, "new-sess", "new-tag")
        sent = signaling_client._test_sent

        await signaling_client.send_terminate("old-sess")

        msg = sent[-1]
        assert msg["data"]["type"] == "terminate"
        assert msg["session_id"] == "old-sess"
        assert msg["tag_id"] == "old-tag"
        assert msg["correlation_id"] == old_corr
        assert signaling_client.session_id == "new-sess"

        await signaling_client.send_candidate("candidate:1 1 udp 1 1.2.3.4 5 typ host", 0)
        assert sent[-1]["session_id"] == "new-sess"
        assert sent[-1]["tag_id"] == "new-tag"
        assert sent[-1]["correlation_id"] == new_corr

    async def test_terminate_of_an_unknown_session_sends_nothing(self, signaling_client):
        """A session the client never saw has no tag to terminate with."""
        await self._open(signaling_client, "live-sess", "live-tag")
        sent = signaling_client._test_sent
        before = len(sent)

        await signaling_client.send_terminate("never-seen")

        assert len(sent) == before
        assert signaling_client.session_id == "live-sess"

    async def test_terminate_without_argument_keeps_closing_the_current_session(self, signaling_client):
        """The old call shape still terminates the most recent session."""
        await self._open(signaling_client, "only-sess", "only-tag")

        await signaling_client.send_terminate()

        assert signaling_client._test_sent[-1]["session_id"] == "only-sess"
        assert signaling_client.session_id is None

    async def test_candidate_for_a_named_session_uses_its_fields(self, signaling_client):
        """send_candidate(session_id=...) addresses that session, not the latest."""
        old_corr = await self._open(signaling_client, "old-sess", "old-tag")
        await self._open(signaling_client, "new-sess", "new-tag")

        await signaling_client.send_candidate("candidate:x", 1, session_id="old-sess")

        msg = signaling_client._test_sent[-1]
        assert msg["session_id"] == "old-sess"
        assert msg["tag_id"] == "old-tag"
        assert msg["correlation_id"] == old_corr

    async def test_push_session_can_be_answered_by_id(self, signaling_client):
        """A session set from a push is addressable even after another offer."""
        signaling_client.set_session_from_push(
            session_id="push-sess", tag_id="push-tag", correlation_id="push-corr", device_id=MOCK_BRIDGE_ID
        )
        await self._open(signaling_client, "offer-sess", "offer-tag")

        await signaling_client.send_answer("v=0\r\nanswer", session_id="push-sess", wait_for_ack=False)

        msg = signaling_client._test_sent[-1]
        assert msg["data"]["type"] == "answer"
        assert msg["session_id"] == "push-sess"
        assert msg["tag_id"] == "push-tag"
        assert msg["correlation_id"] == "push-corr"


class TestCorrelationIds:
    """Each offer needs its own correlation id: acks are matched on it."""

    async def test_offers_sent_from_one_task_get_different_ids(self, signaling_client):
        """id(current_task()) is the same for every offer a task sends."""
        sent = _capture_sends(signaling_client)

        async def ack_soon(session_id):
            await asyncio.sleep(0.01)
            await signaling_client._handle_message({"type": "ack", "status": "ok", "session_id": session_id})

        for session_id in ("s1", "s2"):
            acker = asyncio.create_task(ack_soon(session_id))
            assert await signaling_client.send_offer(device_id=MOCK_BRIDGE_ID, sdp="v=0") == session_id
            await acker

        assert sent[0]["correlation_id"] != sent[1]["correlation_id"]


class TestResubscribeAck:
    """resubscribe() waits for its subscribe ack before returning (bticino_intercom#127)."""

    async def test_offer_waits_for_resubscribe_ack_before_sending(self, signaling_client):
        """An offer sent right after resubscribe() must not hit the server before subscribe completes."""
        subscribe_sent = asyncio.Event()
        release_subscribe_ack = asyncio.Event()
        server_subscribed = False
        events: list[str] = []
        bg_tasks: list[asyncio.Task[None]] = []

        async def mock_ws_send(raw: str) -> None:
            nonlocal server_subscribed
            msg = json.loads(raw)
            if msg.get("action") == "subscribe":
                events.append("subscribe_sent")
                subscribe_sent.set()

                async def _deliver_subscribe_ack() -> None:
                    nonlocal server_subscribed
                    await release_subscribe_ack.wait()
                    server_subscribed = True
                    events.append("subscribe_acked")
                    await signaling_client._handle_message({"type": "ack", "status": "ok", "correlation_id": 0})

                bg_tasks.append(asyncio.create_task(_deliver_subscribe_ack()))
            elif msg.get("action") == "rtc" and msg.get("data", {}).get("type") == "offer":
                events.append("offer_sent")
                assert server_subscribed, "Offer reached server before resubscribe was acknowledged"
                bg_tasks.append(
                    asyncio.create_task(
                        signaling_client._handle_message(
                            {
                                "type": "ack",
                                "status": "ok",
                                "session_id": "sess-after-resub",
                                "tag_id": "tag-after-resub",
                                "correlation_id": msg["correlation_id"],
                            }
                        )
                    )
                )

        mock_ws = MagicMock()
        mock_ws.state = None
        mock_ws.send = AsyncMock(side_effect=mock_ws_send)
        signaling_client._websocket = mock_ws
        signaling_client._is_connected = True

        async def _resubscribe_then_offer() -> str:
            await signaling_client.resubscribe(timeout=2.0)
            return await signaling_client.send_offer(device_id=MOCK_BRIDGE_ID, sdp="v=0\r\n")

        task = asyncio.create_task(_resubscribe_then_offer())
        await subscribe_sent.wait()
        await asyncio.sleep(0.02)
        # Offer must not have gone out while subscribe ack is still pending.
        assert events == ["subscribe_sent"]

        release_subscribe_ack.set()
        assert await task == "sess-after-resub"
        assert events == ["subscribe_sent", "subscribe_acked", "offer_sent"]

    async def test_resubscribe_accepts_string_zero_correlation_id(self, signaling_client):
        """A subscribe ack carrying correlation_id '0' (string) also resolves resubscribe()."""

        async def mock_ws_send(raw: str) -> None:
            asyncio.get_running_loop().call_soon(
                lambda: asyncio.create_task(
                    signaling_client._handle_message({"type": "ack", "status": "ok", "correlation_id": "0"})
                )
            )

        mock_ws = MagicMock()
        mock_ws.send = AsyncMock(side_effect=mock_ws_send)
        signaling_client._websocket = mock_ws
        signaling_client._is_connected = True

        await signaling_client.resubscribe(timeout=2.0)

    async def test_resubscribe_raises_on_error_ack(self, signaling_client):
        """An error status on the subscribe ack raises PyBticinoException."""

        async def mock_ws_send(raw: str) -> None:
            asyncio.get_running_loop().call_soon(
                lambda: asyncio.create_task(
                    signaling_client._handle_message(
                        {
                            "type": "ack",
                            "status": "error",
                            "correlation_id": 0,
                            "error": {"code": 2, "message": "Invalid access_token"},
                        }
                    )
                )
            )

        mock_ws = MagicMock()
        mock_ws.send = AsyncMock(side_effect=mock_ws_send)
        signaling_client._websocket = mock_ws
        signaling_client._is_connected = True

        with pytest.raises(PyBticinoException, match="Signaling resubscription failed"):
            await signaling_client.resubscribe(timeout=2.0)

    async def test_resubscribe_raises_on_timeout(self, signaling_client):
        """If no subscribe ack arrives before timeout, resubscribe() raises and cleans up."""
        mock_ws = MagicMock()
        mock_ws.send = AsyncMock()
        signaling_client._websocket = mock_ws
        signaling_client._is_connected = True

        with pytest.raises(PyBticinoException, match="Timeout waiting for signaling resubscribe ack"):
            await signaling_client.resubscribe(timeout=0.05)

        assert signaling_client._pending_subscribe_ack is None

    async def test_resubscribe_fails_promptly_on_disconnect(self, signaling_client):
        """Disconnecting while awaiting a resubscribe ack fails the waiter immediately."""
        sent = asyncio.Event()

        async def mock_ws_send(raw: str) -> None:
            sent.set()

        mock_ws = MagicMock()
        mock_ws.state = None
        mock_ws.send = AsyncMock(side_effect=mock_ws_send)
        mock_ws.close = AsyncMock()
        signaling_client._websocket = mock_ws
        signaling_client._is_connected = True

        task = asyncio.create_task(signaling_client.resubscribe(timeout=5.0))
        await sent.wait()
        await signaling_client.disconnect()

        with pytest.raises(PyBticinoException, match="disconnected before resubscribe ack"):
            await task

    async def test_resubscribe_keeps_existing_sessions_and_ignores_offer_ack(self, signaling_client):
        """An unrelated offer ack does not resolve resubscribe(), and active sessions stay intact."""
        signaling_client.set_session_from_push(
            session_id="live-view", tag_id="t0", correlation_id="10", device_id=MOCK_BRIDGE_ID
        )
        sent = asyncio.Event()

        async def mock_ws_send(raw: str) -> None:
            sent.set()

        mock_ws = MagicMock()
        mock_ws.send = AsyncMock(side_effect=mock_ws_send)
        signaling_client._websocket = mock_ws
        signaling_client._is_connected = True

        task = asyncio.create_task(signaling_client.resubscribe(timeout=2.0))
        await sent.wait()

        # Unrelated offer ack carrying a session_id must not resolve resubscribe().
        await signaling_client._handle_message(
            {"type": "ack", "status": "ok", "session_id": "other-sess", "tag_id": "t2", "correlation_id": "99"}
        )
        await asyncio.sleep(0)
        assert not task.done()

        await signaling_client._handle_message({"type": "ack", "status": "ok", "correlation_id": 0})
        await task
        assert "live-view" in signaling_client._sessions


class RecordingPersistence:
    """In-memory SessionPersistence that records every call and can fail on demand."""

    def __init__(self, records=None, fail_save=False, fail_load=False):
        self.records = {r.session_id: r for r in (records or [])}
        self.saved = []
        self.cleared = []
        self.fail_save = fail_save
        self.fail_load = fail_load

    async def save_session(self, record):
        self.saved.append(record)
        if self.fail_save:
            raise RuntimeError("storage broken")
        self.records[record.session_id] = record

    async def clear_session(self, session_id):
        self.cleared.append(session_id)
        self.records.pop(session_id, None)

    async def load_sessions(self):
        if self.fail_load:
            raise RuntimeError("storage unreadable")

        return list(self.records.values())


class TestSessionPersistence:
    """An optional hook keeps open sessions visible across restarts (intercom#72)."""

    async def test_a_session_learned_from_an_ack_is_persisted_before_the_offer_returns(self, mock_auth_handler):
        """The record is written before send_offer can return the session id."""
        persistence = RecordingPersistence()
        client = SignalingClient(auth_handler=mock_auth_handler, session_persistence=persistence)
        _capture_sends(client)
        task = await _start_offer(client)

        await client._handle_message({"type": "ack", "status": "ok", "session_id": "sess-1", "tag_id": "tag-1"})
        assert await task == "sess-1"

        assert len(persistence.saved) == 1
        record = persistence.saved[0]
        assert record.session_id == "sess-1"
        assert record.tag_id == "tag-1"
        assert record.device_id == MOCK_BRIDGE_ID
        assert abs(record.timestamp - time.time()) < 5

    async def test_two_sessions_persist_as_two_distinct_records(self, mock_auth_handler):
        """The record is the set of open sessions, not just the latest one."""
        persistence = RecordingPersistence()
        client = SignalingClient(auth_handler=mock_auth_handler, session_persistence=persistence)
        _capture_sends(client)
        first = await _start_offer(client, module_id="unit-1")
        await client._handle_message({"type": "ack", "status": "ok", "session_id": "sess-1", "tag_id": "tag-1"})
        await first
        second = await _start_offer(client, module_id="unit-2")
        await client._handle_message({"type": "ack", "status": "ok", "session_id": "sess-2", "tag_id": "tag-2"})
        await second

        assert [r.session_id for r in persistence.saved] == ["sess-1", "sess-2"]

    async def test_an_incoming_call_is_persisted_when_answered_not_when_it_rings(self, mock_auth_handler):
        """A call that only rang here may be up on the indoor unit: it is not ours to end."""
        persistence = RecordingPersistence()
        client = SignalingClient(auth_handler=mock_auth_handler, session_persistence=persistence)
        _capture_sends(client)

        client.set_session_from_push(
            session_id="push-sess", tag_id="push-tag", correlation_id="push-corr", device_id=MOCK_BRIDGE_ID
        )
        await asyncio.sleep(0)
        assert persistence.saved == []

        await client.send_answer("sdp", session_id="push-sess", wait_for_ack=False)

        assert len(persistence.saved) == 1
        record = persistence.saved[0]
        assert record.session_id == "push-sess"
        assert record.tag_id == "push-tag"
        assert record.device_id == MOCK_BRIDGE_ID

    @staticmethod
    async def _answer(auth_handler, **kwargs):
        """Answer a call and return the client, its storage and the running task."""
        persistence = RecordingPersistence()
        client = SignalingClient(auth_handler=auth_handler, session_persistence=persistence)
        _capture_sends(client)
        client.set_session_from_push(
            session_id="push-sess", tag_id="push-tag", correlation_id="push-corr", device_id=MOCK_BRIDGE_ID
        )
        task = asyncio.create_task(client.send_answer("sdp", session_id="push-sess", **kwargs))
        for _ in range(3):
            await asyncio.sleep(0)
        return client, persistence, task

    async def test_an_answer_is_persisted_while_its_ack_is_pending(self, mock_auth_handler):
        """The device may have taken the call already: an unclean stop here must find the id."""
        client, persistence, task = await self._answer(mock_auth_handler)
        assert not task.done()
        assert list(persistence.records) == ["push-sess"]

        await client._handle_message({"type": "ack", "status": "ok", "correlation_id": "push-corr"})
        await task
        assert list(persistence.records) == ["push-sess"]

    async def test_a_refused_answer_leaves_no_record(self, mock_auth_handler):
        """The call never became ours, so a later connect must not end it."""
        client, persistence, task = await self._answer(mock_auth_handler)
        error = {"code": 2, "message": "Invalid access_token"}
        await client._handle_message({"type": "ack", "status": "error", "correlation_id": "push-corr", "error": error})

        assert (await task)["error"] == error
        assert persistence.records == {}

    async def test_an_answer_without_an_ack_keeps_its_record(self, mock_auth_handler):
        """A lost ack says nothing about the answer: the device may be holding a slot for it."""
        _client, persistence, task = await self._answer(mock_auth_handler, timeout=0.01)
        with pytest.raises(PyBticinoException, match="Timeout"):
            await task

        assert list(persistence.records) == ["push-sess"]

    async def test_send_terminate_clears_only_its_own_record(self, mock_auth_handler):
        """A clean terminate closes one session on the bridge and one record in storage."""
        persistence = RecordingPersistence(
            [
                PersistedSession(session_id="push-sess", tag_id="push-tag", device_id=MOCK_BRIDGE_ID, timestamp=0.0),
                PersistedSession(session_id="other-sess", tag_id="other-tag", device_id=MOCK_BRIDGE_ID, timestamp=0.0),
            ]
        )
        client = SignalingClient(auth_handler=mock_auth_handler, session_persistence=persistence)
        client.set_session_from_push(
            session_id="push-sess", tag_id="push-tag", correlation_id="push-corr", device_id=MOCK_BRIDGE_ID
        )
        _capture_sends(client)

        await client.send_terminate("push-sess")

        assert persistence.cleared == ["push-sess"]
        assert "other-sess" in persistence.records

    async def test_a_failing_save_does_not_break_the_ack_flow(self, mock_auth_handler):
        """Storage failures are logged, not raised into the signaling path."""
        persistence = RecordingPersistence(fail_save=True)
        client = SignalingClient(auth_handler=mock_auth_handler, session_persistence=persistence)
        _capture_sends(client)
        task = await _start_offer(client)

        await client._handle_message({"type": "ack", "status": "ok", "session_id": "sess-1", "tag_id": "tag-1"})

        assert await task == "sess-1"


class TestOrphanCleanup:
    """Each connect terminates the sessions a previous incarnation left open."""

    @staticmethod
    def _client_with_records(mock_auth_handler, records, fail_load=False):
        persistence = RecordingPersistence(list(records), fail_load=fail_load)
        client = SignalingClient(auth_handler=mock_auth_handler, session_persistence=persistence)
        sent = _capture_sends(client)
        return client, persistence, sent

    async def test_a_fresh_orphan_is_terminated_with_its_own_ids_and_a_fresh_correlation(self, mock_auth_handler):
        """The terminate addresses exactly the persisted ids, not anything in memory."""
        client, persistence, sent = self._client_with_records(
            mock_auth_handler,
            [
                PersistedSession(
                    session_id="orphan-1", tag_id="tag-1", device_id=MOCK_BRIDGE_ID, timestamp=time.time() - 10
                )
            ],
        )

        await client._cleanup_orphaned_sessions()

        assert len(sent) == 1
        msg = sent[0]
        assert msg["action"] == "rtc"
        assert msg["data"] == {"type": "terminate"}
        assert msg["session_id"] == "orphan-1"
        assert msg["tag_id"] == "tag-1"
        assert msg["device_id"] == MOCK_BRIDGE_ID
        assert msg["correlation_id"]
        assert persistence.records == {}

    async def test_a_stale_orphan_is_dropped_without_a_terminate(self, mock_auth_handler):
        """Past the window the bridge has reaped the session on its own."""
        client, persistence, sent = self._client_with_records(
            mock_auth_handler,
            [
                PersistedSession(
                    session_id="stale", tag_id="tag-1", device_id=MOCK_BRIDGE_ID, timestamp=time.time() - 301
                )
            ],
        )

        await client._cleanup_orphaned_sessions()

        assert sent == []
        assert persistence.records == {}

    async def test_a_live_session_is_never_terminated_by_the_cleanup(self, mock_auth_handler):
        """A session this client holds is left alone, and its record stays for the next unclean stop."""
        client, persistence, sent = self._client_with_records(
            mock_auth_handler,
            [
                PersistedSession(
                    session_id="live-sess", tag_id="live-tag", device_id=MOCK_BRIDGE_ID, timestamp=time.time()
                )
            ],
        )
        client.set_session_from_push(
            session_id="live-sess", tag_id="live-tag", correlation_id="live-corr", device_id=MOCK_BRIDGE_ID
        )

        await client._cleanup_orphaned_sessions()

        assert sent == []
        assert list(persistence.records) == ["live-sess"]

    async def test_a_record_without_tag_and_device_is_dropped_without_a_terminate(self, mock_auth_handler):
        """Without the pair there is no valid terminate to build."""
        client, persistence, sent = self._client_with_records(
            mock_auth_handler,
            [PersistedSession(session_id="idless", tag_id=None, device_id=None, timestamp=time.time())],
        )

        await client._cleanup_orphaned_sessions()

        assert sent == []
        assert persistence.records == {}

    async def test_mixed_records_are_handled_individually(self, mock_auth_handler):
        """Only the fresh, addressable orphan is terminated; every record is dropped."""
        client, persistence, sent = self._client_with_records(
            mock_auth_handler,
            [
                PersistedSession(
                    session_id="stale", tag_id="tag-s", device_id=MOCK_BRIDGE_ID, timestamp=time.time() - 900
                ),
                PersistedSession(
                    session_id="fresh", tag_id="tag-f", device_id=MOCK_BRIDGE_ID, timestamp=time.time() - 5
                ),
                PersistedSession(session_id="idless", tag_id=None, device_id=None, timestamp=time.time() - 5),
            ],
        )

        await client._cleanup_orphaned_sessions()

        assert [m["session_id"] for m in sent] == ["fresh"]
        assert persistence.cleared == ["stale", "fresh", "idless"]
        assert persistence.records == {}

    async def test_a_failing_load_does_not_raise(self, mock_auth_handler):
        """An unreadable store skips the cleanup instead of breaking connect()."""
        client, _persistence, sent = self._client_with_records(
            mock_auth_handler,
            [PersistedSession(session_id="x", tag_id="t", device_id=MOCK_BRIDGE_ID, timestamp=time.time())],
            fail_load=True,
        )
        await client._cleanup_orphaned_sessions()

        assert sent == []

    async def test_a_failing_terminate_still_drops_the_record_and_moves_on(self, mock_auth_handler):
        """A broken socket cannot leave records behind for endless retries."""

        async def broken_send(msg):
            raise PyBticinoException("Signaling WS not connected")

        client, persistence, _sent = self._client_with_records(
            mock_auth_handler,
            [PersistedSession(session_id="x", tag_id="t", device_id=MOCK_BRIDGE_ID, timestamp=time.time() - 5)],
        )
        client._send = broken_send

        await client._cleanup_orphaned_sessions()

        assert persistence.cleared == ["x"]
        assert "x" not in persistence.records

    async def test_a_client_without_a_hook_skips_the_cleanup(self, mock_auth_handler):
        """Without a hook nothing is loaded, terminated or stored."""
        client = SignalingClient(auth_handler=mock_auth_handler)
        _capture_sends(client)

        await client._cleanup_orphaned_sessions()

        assert client._sessions == {}
