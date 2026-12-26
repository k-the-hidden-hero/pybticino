"""WebRTC signaling client for BTicino intercom devices.

Connects to the Netatmo signaling WebSocket (wss://app.netatmo.net/appws/)
to exchange SDP offers/answers and ICE candidates with BTicino devices.

This is separate from the push WebSocket (WebsocketClient) which receives
event notifications. The signaling WS uses app_type "app_security" and
handles the RTC call setup/teardown.

Browser compatibility note:
    The BTicino BNC1 firmware uses hardcoded Chrome-compatible RTP payload
    type numbers (PT=111 for Opus, PT=109 for H264) regardless of what is
    negotiated in the SDP answer. This makes WebRTC streaming Chrome-only.
    Firefox uses different PT assignments and silently drops the mismatched
    packets. The signaling layer works correctly with all browsers — the
    incompatibility is at the RTP payload type level in the device firmware.
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass, field
import itertools
import json
import logging
import time
from typing import Any

import websockets
from websockets.protocol import State

from ._connection import close_websocket, open_websocket, refusal, subscribe
from .auth import AuthHandler
from .const import RTC_WS_URL
from .exceptions import ApiError, AuthError, PyBticinoException
from .sdp import answer_without_media

_LOGGER = logging.getLogger(__name__)

# How long to wait for the ack of an answer. The official app registers a 10 s
# pending ack for every outgoing signaling message, whatever its type.
ANSWER_ACK_TIMEOUT = 10
OFFER_ACK_TIMEOUT = 30

# How old a session left open may be, in seconds, for the next connection to
# still close it. The official app gives it 30 s, but Home Assistant alone takes
# longer than that to restart, and closing a session that is gone does no harm.
LEFT_OPEN_MAX_AGE = 300

# The pace of a refusal, in seconds. The device drops an unmute that reaches it
# too early, and it was seen to stop ringing with a terminate 2 s after one.
REFUSAL_UNMUTE_DELAY = 1
REFUSAL_HOLD = 2

NIL_SESSION = 21  # The error for a message about a session that is gone.

# Type aliases for callbacks
OnAnswerCallback = Callable[[str, str], Awaitable[None]]  # (session_id, sdp)
OnCandidateCallback = Callable[[str, dict], Awaitable[None]]  # (session_id, ice_candidate)
OnEventCallback = Callable[[str, str, dict], Awaitable[None]]  # (session_id, event_type, data)


@dataclass(frozen=True, slots=True)
class SessionHandler:
    """Who receives the messages of one session.

    One client carries every session of the account. A handler given with an
    offer or an answer gets the messages of that session and of no other.
    """

    on_answer: OnAnswerCallback | None = None
    on_candidate: OnCandidateCallback | None = None
    on_event: OnEventCallback | None = None


@dataclass(slots=True)
class _Session:
    """What the server needs, besides the session id, to address one session."""

    tag_id: str | None
    correlation_id: str | None
    device_id: str | None
    handler: SessionHandler | None = field(default=None, kw_only=True)
    ended: bool = field(default=False, kw_only=True)
    # When the cloud confirmed that the session is ours: it took our offer or
    # our answer. Until then a call may belong to whoever else has answered it.
    opened: float | None = field(default=None, kw_only=True)


def _subscribe_message(access_token: str) -> str:
    """Return the message that subscribes a connection to the signaling."""
    return json.dumps(
        {
            "action": "subscribe",
            "access_token": access_token,
            "app_type": "app_security",
            "version": "1.0",
            "platform": "android",
        }
    )


def _terminate_message(
    session_id: str, tag_id: str | None, device_id: str | None, correlation_id: str | None
) -> dict[str, Any]:
    """Return the message that closes a session."""
    return {
        "action": "rtc",
        "data": {"type": "terminate"},
        "session_id": session_id,
        "tag_id": tag_id,
        "device_id": device_id,
        "correlation_id": correlation_id,
    }


class SignalingClient:
    """Handles the WebRTC signaling WebSocket for BTicino devices.

    This client connects to the Netatmo signaling endpoint, subscribes
    using the "app_security" app type, and provides methods to send/receive
    WebRTC signaling messages (offer, answer, ICE candidates, terminate).
    """

    def __init__(
        self,
        auth_handler: AuthHandler,
        on_answer: OnAnswerCallback | None = None,
        on_candidate: OnCandidateCallback | None = None,
        on_event: OnEventCallback | None = None,
        *,
        open_sessions: Iterable[dict[str, Any]] = (),
        on_sessions_changed: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> None:
        """Initialize the signaling client.

        Args:
            auth_handler: An authenticated AuthHandler instance.
            on_answer: Async callback invoked when an answer SDP is received.
                       Called with (session_id, sdp).
            on_candidate: Async callback invoked when an ICE candidate is received.
                          Called with (session_id, ice_candidate_dict).
            on_event: Async callback for other signaling events (rescind, terminate).
                      Called with (session_id, event_type, full_data).
            open_sessions: What `on_sessions_changed` was last called with
                      before the process stopped. The first connection closes
                      these sessions, because each one holds a peer slot of the
                      device, which has very few.
            on_sessions_changed: Called with the sessions this client has open,
                      as JSON-serializable dicts, whenever they change. Store
                      them right away, for the next start.

        The callbacks get the messages of every session that has no handler of
        its own (see `send_offer` and `send_answer`).

        """
        self._auth_handler = auth_handler
        self._on_answer = on_answer
        self._on_candidate = on_candidate
        self._on_event = on_event
        self._websocket: websockets.ClientConnection | None = None
        self._listener_task: asyncio.Task | None = None
        self._connection_lock = asyncio.Lock()
        self._is_connected = False

        # Correlation ids for outgoing offers: numeric strings, like the app's,
        # unique per client. Acks are matched on them, so they must not repeat.
        self._correlation_ids = itertools.count(time.time_ns() // 1_000_000)

        # Pending ack futures: correlation_id -> Future[dict]
        self._pending_acks: dict[str, asyncio.Future] = {}
        # The session each offer without an ack asked for, on its correlation
        # id. An offer nobody waits for any more stays here, so that a late ack
        # can still be told to close the session it opened.
        self._offered_sessions: dict[str, _Session] = {}
        # Serialized resubscribe state so callers wait for the subscribe ack (correlation_id 0)
        self._resubscribe_lock = asyncio.Lock()
        self._pending_subscribe_ack: asyncio.Future[dict[str, Any]] | None = None
        # Answers waiting for their ack: correlation_id -> Future[dict]. Kept
        # apart from the offers: an answer's ack carries no new session state,
        # so it must not be taken for the ack of an offer, nor overwrite the
        # session it belongs to.
        self._pending_answer_acks: dict[str, asyncio.Future] = {}
        # Player commands waiting for their ack, on the id each one carries.
        self._pending_player_acks: dict[str, asyncio.Future] = {}
        # Sessions already taken off hold: ``unmute`` toggles, so it goes out
        # once per session.
        self._unmuted_sessions: set[str] = set()

        # Every open session, so a caller holding several can address one.
        self._sessions: dict[str, _Session] = {}

        # Sessions this client has forgotten without closing them: before a
        # restart, or in disconnect().
        self._left_open = list(open_sessions)
        self._on_sessions_changed = on_sessions_changed
        self._reported_sessions = list(self._left_open)

        # Most recent session (set after successful offer ack). Used when a
        # send method is called without a session_id.
        self._session_id: str | None = None
        self._tag_id: str | None = None
        self._correlation_id: str | None = None
        self._device_id: str | None = None

    @property
    def is_connected(self) -> bool:
        """Return True if the signaling WS is connected and subscribed."""
        return self._is_connected

    @property
    def session_id(self) -> str | None:
        """Return the current signaling session ID."""
        return self._session_id

    async def connect(self) -> None:
        """Connect to the signaling WebSocket and subscribe."""
        async with self._connection_lock:
            if self._is_connected:
                _LOGGER.debug("Signaling client already connected")
                return

            _LOGGER.info("Connecting to signaling WS: %s", RTC_WS_URL)
            self._fail_pending("Signaling socket closed before the ack")
            try:
                self._websocket = await open_websocket(RTC_WS_URL)
                await self._subscribe()
                self._listener_task = asyncio.create_task(self._listen())
                self._is_connected = True
                _LOGGER.info("Signaling client connected and subscribed")
                await self._close_left_open()

            except BaseException as e:
                self._is_connected = False
                if self._websocket and self._websocket.state != State.CLOSED:
                    with suppress(websockets.exceptions.WebSocketException):
                        await self._websocket.close()
                self._websocket = None
                self._listener_task = None
                if isinstance(e, AuthError | ApiError) or not isinstance(e, Exception):
                    raise  # typed errors as they are, and cancellation
                err_msg = f"Signaling connection failed: {str(e) or type(e).__name__}"
                raise PyBticinoException(err_msg) from e

    async def disconnect(self) -> None:
        """Disconnect from the signaling WebSocket."""
        async with self._connection_lock:
            if not self._is_connected and not self._websocket:
                return

            _LOGGER.info("Disconnecting signaling client")
            self._is_connected = False

            self._fail_pending("Signaling disconnected before the ack")

            listener, self._listener_task = self._listener_task, None
            ws, self._websocket = self._websocket, None

            # Clear session state
            self._left_open = self._open_sessions()
            self._sessions.clear()
            self._unmuted_sessions.clear()
            self._session_id = None
            self._tag_id = None
            self._correlation_id = None
            self._device_id = None

            await close_websocket(listener, ws)
            _LOGGER.info("Signaling client disconnected")

    def _fail_pending(self, reason: str) -> None:
        """Fail every message still waiting for its ack.

        No ack can arrive on a closed socket. Without this, an offer sent just
        before the socket goes away waits out its whole timeout.
        """
        for pending in (self._pending_acks, self._pending_answer_acks, self._pending_player_acks):
            for fut in pending.values():
                if not fut.done():
                    fut.set_exception(PyBticinoException(reason))
            pending.clear()
        self._offered_sessions.clear()

        subscribe_ack = self._pending_subscribe_ack
        self._pending_subscribe_ack = None
        if subscribe_ack is not None and not subscribe_ack.done():
            subscribe_ack.set_exception(PyBticinoException(reason))

    async def _subscribe(self) -> None:
        """Subscribe to the signaling WS with app_security."""
        if not self._websocket:
            raise PyBticinoException("Signaling WS not connected")
        await subscribe(self._auth_handler, self._exchange_subscribe)

    async def _exchange_subscribe(self, access_token: str) -> dict[str, Any]:
        """Send a subscription and return the response, before the listener starts."""
        assert self._websocket is not None  # noqa: S101  # _subscribe checked
        await self._websocket.send(_subscribe_message(access_token))
        response = json.loads(await asyncio.wait_for(self._websocket.recv(), timeout=30))
        _LOGGER.debug("Signaling subscribe response: %s", response)
        return response

    async def _listen(self) -> None:
        """Listen for incoming signaling messages."""
        ws = self._websocket
        if not ws:
            return

        _LOGGER.debug("Signaling listener started")
        try:
            async for message_raw in ws:
                try:
                    message = json.loads(message_raw)
                    _LOGGER.debug("Signaling received: %s", message)
                    if message.get("type") == "ack" and self._websocket is not ws:
                        continue  # What it answers was given up with this connection.
                    await self._handle_message(message)
                except json.JSONDecodeError:
                    _LOGGER.warning("Non-JSON signaling message: %s", message_raw)
                except Exception:
                    _LOGGER.exception("Error handling signaling message")

        except websockets.exceptions.ConnectionClosedOK as e:
            _LOGGER.info("Signaling WS closed normally (code=%s)", e.code)
        except websockets.exceptions.ConnectionClosedError as e:
            _LOGGER.warning("Signaling WS closed with error (code=%s)", e.code)
        except asyncio.CancelledError:
            _LOGGER.debug("Signaling listener cancelled")
            raise
        finally:
            # Also when the server closes the socket, not only on disconnect().
            # Not when a new connection has already taken this one's place.
            if self._websocket is ws:
                self._is_connected = False
                self._fail_pending("Signaling socket closed before the ack")
            _LOGGER.info("Signaling listener stopped")

    async def _handle_message(self, message: dict[str, Any]) -> None:
        """Route incoming signaling messages to appropriate handlers."""
        msg_top_type = message.get("type", "")

        # Ack responses: type=ack with session_id + tag_id
        if msg_top_type == "ack":
            await self._handle_ack(message)
            return

        data = message.get("data", {})
        msg_type = data.get("type", "")
        session_id = message.get("session_id") or self._session_id or ""
        session = self._sessions.get(session_id)
        handler = (session and session.handler) or SessionHandler(self._on_answer, self._on_candidate, self._on_event)

        if msg_type == "answer":
            sdp = data.get("session_description", {}).get("sdp", "")
            if handler.on_answer and sdp:
                await handler.on_answer(session_id, sdp)

        elif msg_type == "candidate":
            ice = data.get("ice_candidate", {})
            if handler.on_candidate and ice:
                await handler.on_candidate(session_id, ice)

        elif msg_type in ("rescind", "terminate"):
            self.mark_session_ended(session_id)
            if handler.on_event:
                await handler.on_event(session_id, msg_type, message)

        elif message.get("error"):
            _LOGGER.warning("The cloud reported an error: %s", message)

        else:
            _LOGGER.debug("Unhandled signaling message type: %s", msg_type)

    async def _handle_ack(self, message: dict[str, Any]) -> None:
        """Handle an ack response (session_id + tag_id) from the server.

        Only the offer ack contains session_id and tag_id. Subsequent acks
        (for ICE candidates, etc.) have None for both fields. We must NOT
        overwrite the session state with None, or terminate will fail with
        'data/tag_id must be string'.
        """
        session_id = message.get("session_id")
        tag_id = message.get("tag_id")
        corr = message.get("correlation_id")
        _LOGGER.debug("Received ack: session_id=%s, tag_id=%s", session_id, tag_id)

        waiter = self._pending_acks.get(str(corr))
        if (waiter is None or waiter.done()) and (late := self._offered_sessions.pop(str(corr), None)):
            # Whoever made this offer has given up. The session it opened holds
            # one of the device's few peer slots until it is closed.
            if session_id:
                late.tag_id = tag_id
                late.opened = time.time()
                self._add_session(session_id, late)
                await self.send_terminate(session_id)
            return

        # Only update session state if the ack carries real values
        if session_id is not None:
            self._session_id = session_id
        if tag_id is not None:
            self._tag_id = tag_id

        if (
            self._pending_subscribe_ack is not None
            and not self._pending_subscribe_ack.done()
            and session_id is None
            and corr in (0, "0")
        ):
            self._pending_subscribe_ack.set_result(message)
            return

        if corr and str(corr) in self._pending_player_acks:
            fut = self._pending_player_acks.pop(str(corr))
            if not fut.done():
                fut.set_result(message)
            return

        answer_corr = self._match_pending_answer(message)
        if answer_corr is not None:
            fut = self._pending_answer_acks.pop(answer_corr)
            if not fut.done():
                fut.set_result(message)
            return

        corr_id = self._match_pending_offer(message)
        if corr_id is None:
            # A subscribe, candidate or terminate ack: no offer is waiting on it.
            if error := message.get("error"):
                gone = isinstance(error, dict) and error.get("code") == NIL_SESSION
                _LOGGER.log(logging.DEBUG if gone else logging.WARNING, "The cloud refused a message: %s", message)
            return

        fut = self._pending_acks.pop(corr_id)
        session = self._offered_sessions.pop(corr_id, None) or _Session(None, corr_id, None)
        if session_id and not message.get("error"):
            session.tag_id = tag_id
            session.opened = time.time()
            self._add_session(session_id, session)
        if not fut.done():
            fut.set_result(message)

    def _add_session(self, session_id: str, session: _Session) -> None:
        """Remember a session, and forget the ones that have ended meanwhile.

        A session the device ended is kept until then, because a caller may
        still send its own terminate for it.
        """
        self._sessions = {sid: known for sid, known in self._sessions.items() if not known.ended}
        self._sessions[session_id] = session
        self._unmuted_sessions &= self._sessions.keys()
        self._report_sessions()

    def mark_session_ended(self, session_id: str) -> None:
        """Let the client forget a session that is over.

        The client does this by itself when the end arrives on the signaling
        socket. The end of an incoming call arrives as a push instead, so
        whoever called `set_session_from_push` for it reports its end here.
        """
        if session := self._sessions.get(session_id):
            session.ended = True
            self._report_sessions()

    def _open_sessions(self) -> list[dict[str, Any]]:
        """Return the sessions on the device that are ours to close."""
        return self._left_open + [
            {"session_id": sid, "tag_id": session.tag_id, "device_id": session.device_id, "opened": session.opened}
            for sid, session in self._sessions.items()
            if session.opened and not session.ended
        ]

    def _report_sessions(self) -> None:
        """Hand the open sessions to the caller, if they have changed."""
        sessions = self._open_sessions()
        if self._on_sessions_changed and sessions != self._reported_sessions:
            self._reported_sessions = sessions
            self._on_sessions_changed(sessions)

    async def _close_left_open(self) -> None:
        """Give back the peer slots of the sessions nobody can use any more."""
        left_open, self._left_open = self._left_open, []
        for left in left_open:
            if time.time() - left["opened"] < LEFT_OPEN_MAX_AGE:
                _LOGGER.info("Closing session %s, left open before", left["session_id"])
                corr_id = str(next(self._correlation_ids))
                try:
                    await self._send(_terminate_message(left["session_id"], left["tag_id"], left["device_id"], corr_id))
                except PyBticinoException:
                    self._left_open.append(left)  # The next connection tries again.
        self._report_sessions()

    def _match_pending_answer(self, ack: dict[str, Any]) -> str | None:
        """Return the correlation id of the pending answer this ack answers.

        Only an ack echoing a waiting answer's correlation id counts. There is
        no fallback on the session id: the acks of a resubscribe and of a
        candidate arrive on the same socket, and taking either for the answer's
        ack is what let candidates go out before the device had accepted the
        answer (bticino_intercom#72).
        """
        corr = ack.get("correlation_id")
        if not corr:
            return None
        corr = str(corr)
        return corr if corr in self._pending_answer_acks else None

    def _match_pending_offer(self, ack: dict[str, Any]) -> str | None:
        """Return the correlation id of the pending offer this ack answers.

        An ack that echoes a pending offer's correlation id answers that offer.
        Otherwise only an ack carrying the id of a new session can be an offer
        ack. The resubscribe ack sent before every offer has none, and the late
        ack of an answer names the call it answered.
        """
        corr = ack.get("correlation_id")
        if corr is not None and str(corr) in self._pending_acks:
            return str(corr)
        if not ack.get("session_id") or ack["session_id"] in self._sessions:
            return None
        return next((cid for cid, fut in self._pending_acks.items() if not fut.done()), None)

    def _resolve_session(self, session_id: str | None) -> tuple[str, _Session] | None:
        """Return the id and fields of the named session, or of the current one."""
        sid = session_id or self._session_id
        if not sid:
            return None
        record = self._sessions.get(sid)
        if record is not None:
            return sid, record
        if sid == self._session_id:
            return sid, _Session(tag_id=self._tag_id, correlation_id=self._correlation_id, device_id=self._device_id)
        return None

    async def _send(self, message: dict[str, Any]) -> None:
        """Send a JSON message on the signaling WS."""
        if not self._websocket or self._websocket.state == State.CLOSED:
            raise PyBticinoException("Signaling WS not connected")
        _LOGGER.debug("Signaling send: %s", message)
        try:
            await self._websocket.send(json.dumps(message))
        except websockets.exceptions.ConnectionClosed as e:
            err_msg = "Signaling WS closed while sending"
            raise PyBticinoException(err_msg) from e

    def _check_can_wait(self) -> None:
        """Refuse to wait for an ack inside a callback, where none can arrive.

        The listener reads the acks, and it waits for the callback to return.
        """
        if asyncio.current_task() is self._listener_task:
            err_msg = "Cannot wait for an ack inside a callback: start a task for it"
            raise PyBticinoException(err_msg)

    async def resubscribe(self, timeout: float = 10.0) -> None:
        """Re-subscribe on the existing connection with a fresh token and wait for ack.

        Sends a new subscribe message with a refreshed OAuth token on the
        current WebSocket connection and waits for the server's subscribe ack
        (correlation_id 0) before returning, keeping existing sessions intact
        while avoiding a race where a subsequent offer/answer reaches the
        server before the token refresh is processed. If the cloud refuses the
        token although it had not expired, it is renewed once.

        A connection on which no ack arrives is dead. It is dropped, so that
        `ensure_connected` opens a new one; the sessions are kept.

        Args:
            timeout: Maximum seconds to wait for the subscribe ack.

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If a token cannot be obtained.
            PyBticinoException: If not connected, if the cloud refuses the
                subscription, if the connection closes, or if waiting times out.

        """
        self._check_can_wait()
        async with self._resubscribe_lock:
            if not self._websocket or not self._is_connected:
                raise PyBticinoException("Cannot resubscribe: no active signaling connection")

            _LOGGER.info("Re-subscribing signaling")

            async def exchange(access_token: str) -> dict[str, Any]:
                return await self._exchange_resubscribe(access_token, timeout)

            await subscribe(self._auth_handler, exchange)

    async def _exchange_resubscribe(self, access_token: str, timeout: float) -> dict[str, Any]:
        """Send a subscription while the listener runs, and return its ack."""
        ws = self._websocket
        if not ws or not self._is_connected:
            raise PyBticinoException("Cannot resubscribe: no active signaling connection")
        ack_future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_subscribe_ack = ack_future
        try:
            await ws.send(_subscribe_message(access_token))
            return await asyncio.wait_for(ack_future, timeout=timeout)
        except websockets.exceptions.ConnectionClosed as e:
            self._is_connected = False  # The listener may be busy, and not know yet.
            err_msg = "Signaling WS closed while resubscribing"
            raise PyBticinoException(err_msg) from e
        except TimeoutError as e:
            # Not a polite close: the other end would have to answer that too.
            self._is_connected = False
            ws.transport.abort()
            err_msg = "Timeout waiting for signaling resubscribe ack"
            raise PyBticinoException(err_msg) from e
        finally:
            if self._pending_subscribe_ack is ack_future:
                self._pending_subscribe_ack = None

    async def ensure_connected(self) -> None:
        """Ensure the signaling WS is connected, reconnecting if needed."""
        if self._is_connected and self._websocket and self._websocket.state != State.CLOSED:
            return
        _LOGGER.info("Signaling not connected, reconnecting...")
        # It may be closed without the listener's notice. disconnect() would also
        # forget the sessions, and with them a call that is ringing.
        self._is_connected = False
        await self.connect()

    async def ensure_ready(self, timeout: float = 10.0) -> None:
        """Ensure that somebody answers on the signaling WS, with a good token.

        A connection can look open and be dead, or hold a token the cloud no
        longer takes. Call this before a message whose loss matters: an offer,
        an answer, or the terminate that rejects a call.

        Args:
            timeout: Maximum seconds to wait for a sign of life on the
                connection already open.

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If a token cannot be obtained.
            PyBticinoException: If there is no working connection.

        """
        await self.ensure_connected()
        try:
            await self.resubscribe(timeout)
        except PyBticinoException:
            if self._is_connected:
                raise
            await self.ensure_connected()  # It was dead: this opens a new one.

    async def send_offer(
        self,
        device_id: str,
        sdp: str,
        module_id: str | None = None,
        *,
        handler: SessionHandler | None = None,
    ) -> str:
        """Send an SDP offer to initiate a call.

        Args:
            device_id: The bridge MAC address.
            sdp: The SDP offer string from the local PeerConnection.
            module_id: Optional module ID (external unit) to call.
            handler: Who receives the messages of the session this offer
                opens. The first of them can arrive before this method
                returns. Without one, they go to the client's own callbacks.

        Returns:
            The session_id assigned by the server.

        Raises:
            PyBticinoException: If the cloud refuses the offer, the ack does
                not arrive in time or the socket closes first. If the caller
                gives up and the ack arrives later, the client closes the
                session it opened.

        """
        self._check_can_wait()
        correlation_id = str(next(self._correlation_ids))
        self._device_id = device_id
        self._correlation_id = correlation_id

        session_desc: dict[str, Any] = {"type": "call", "sdp": sdp}
        if module_id:
            session_desc["module_id"] = module_id

        message = {
            "action": "rtc",
            "data": {
                "type": "offer",
                "session_description": session_desc,
            },
            "device_id": device_id,
            "correlation_id": correlation_id,
        }

        # Create a future to wait for the ack
        loop = asyncio.get_running_loop()
        ack_future: asyncio.Future[dict] = loop.create_future()
        self._pending_acks[correlation_id] = ack_future
        session = _Session(tag_id=None, correlation_id=correlation_id, device_id=device_id, handler=handler)
        self._offered_sessions[correlation_id] = session

        try:
            await self._send(message)
            ack = await asyncio.wait_for(ack_future, timeout=OFFER_ACK_TIMEOUT)
        except (TimeoutError, asyncio.CancelledError) as e:
            if ack_future.done() and not ack_future.cancelled():
                # The ack came in the very moment the caller gave up.
                with suppress(PyBticinoException):
                    if opened := ack_future.result().get("session_id"):
                        await self.send_terminate(opened)
            if isinstance(e, asyncio.CancelledError):
                raise
            err_msg = "Timeout waiting for offer ack"
            raise PyBticinoException(err_msg) from e
        finally:
            self._pending_acks.pop(correlation_id, None)

        session_id = ack.get("session_id")
        if ack.get("error") or not session_id:
            raise refusal(ack, "Offer")
        _LOGGER.info("Offer sent, session_id=%s", session_id)
        return session_id

    async def send_answer(
        self,
        sdp: str,
        session_id: str | None = None,
        *,
        wait_for_ack: bool = True,
        timeout: float = ANSWER_ACK_TIMEOUT,
        handler: SessionHandler | None = None,
    ) -> dict[str, Any] | None:
        """Send an SDP answer (for incoming calls) and wait for its ack.

        The device refuses an ICE candidate that arrives before it has accepted
        the answer ("code 13, Received ICE candidate before answer"), so a
        caller awaits this before trickling candidates.

        The ack is matched on the session's correlation id, not on a fresh one:
        the cloud acks an answer with the correlation id of the offer that
        opened the session, whatever the answer carried. Measured on an
        EasyKit/BDIY by answering with a correlation id of our own, which came
        back acked under the offer's (bticino_intercom#72).

        Args:
            sdp: The SDP answer string.
            session_id: The session to answer. Defaults to the most recent one.
            wait_for_ack: Whether to wait for the ack before returning.
            timeout: How long to wait for it, in seconds.
            handler: Who receives the messages of this session from now on.
                Without one, they go to the client's own callbacks.

        Returns:
            The ack, or ``None`` when not waiting for it. A refused answer is
            returned rather than raised: the ack carries the reason, and only
            the caller can act on it. A stale OAuth token, for instance, acks
            with ``{"code": 2, "message": "Invalid access_token"}``. To avoid
            that one, call `resubscribe` before answering: it sends the current
            token again and renews it if the cloud refuses it. Reconnecting
            also works, but a disconnect forgets every session, so
            `set_session_from_push` would have to be called again with the
            push's fields first.

        Raises:
            PyBticinoException: If there is no session to answer, an answer to
                it is already waiting for its ack, the socket closes first, or
                the ack does not arrive within the timeout.

        """
        if wait_for_ack:
            self._check_can_wait()
        resolved = self._resolve_session(session_id)
        if resolved is None:
            raise PyBticinoException("No active session to send answer to")
        sid, session = resolved

        # Both answers would be acked under the same correlation id, with no
        # way to tell which ack is whose.
        corr_id = str(session.correlation_id) if session.correlation_id else None
        if wait_for_ack and corr_id is not None and corr_id in self._pending_answer_acks:
            err_msg = f"An answer to session {sid} is already waiting for its ack"
            raise PyBticinoException(err_msg)

        message = {
            "action": "rtc",
            "data": {
                "type": "answer",
                "session_description": {
                    "type": "call",
                    "sdp": sdp,
                },
            },
            "session_id": sid,
            "tag_id": session.tag_id,
            "device_id": session.device_id,
            "correlation_id": session.correlation_id,
        }

        if handler is not None:
            session.handler = handler

        ack_future: asyncio.Future[dict] | None = None
        if wait_for_ack and corr_id is not None:
            ack_future = asyncio.get_running_loop().create_future()
            self._pending_answer_acks[corr_id] = ack_future
        elif wait_for_ack:
            # Nothing to match an ack on. Rather than block for the timeout,
            # send and let the caller proceed as it did before.
            _LOGGER.debug("Session %s has no correlation id; not waiting for the answer ack", sid)

        try:
            await self._send(message)
            _LOGGER.info("Answer sent for session %s", sid)
            if ack_future is None:
                return None
            ack = await asyncio.wait_for(ack_future, timeout=timeout)
        except TimeoutError as e:
            err_msg = f"Timeout waiting for the ack of the answer to session {sid}"
            raise PyBticinoException(err_msg) from e
        finally:
            # A failed send, a timeout or a cancelled caller must not leave the
            # future behind. Only remove our own: a terminate may have failed
            # it and let a later answer register under the same id.
            if ack_future and corr_id and self._pending_answer_acks.get(corr_id) is ack_future:
                del self._pending_answer_acks[corr_id]

        if ack.get("error"):
            _LOGGER.warning("Answer to session %s refused: %s", sid, ack["error"])
        else:
            _LOGGER.debug("Answer to session %s acked", sid)
            session.opened = time.time()
            self._report_sessions()
        return ack

    async def send_player(
        self,
        value: str,
        session_id: str | None = None,
        *,
        wait_for_ack: bool = True,
        timeout: float = ANSWER_ACK_TIMEOUT,
    ) -> dict[str, Any] | None:
        """Send a ``player`` command on a session and wait for its ack.

        Answering a call is two messages, not one. The official app's answer
        button sends ``unmute`` on the session it has just answered, and until
        that arrives an EasyKit/BDIY keeps ringing: it never reports
        ``accepted_call`` and leaves the outdoor microphone and speaker closed,
        even though its video already flows.

        ``unmute`` toggles: a second one mutes the call again in both
        directions, while the device's RTCP receiver report still shows the
        client's audio arriving unharmed. The client therefore refuses a second
        ``unmute`` on the same session, whatever the caller does; the mark is
        dropped when the session ends or when the device refuses the command.

        The one ordering rule is that it must follow the device's own
        ``incoming_call`` status push, which on a BDIY can trail the call offer
        by more than a second; earlier than that the device drops it silently
        and never reports ``accepted_call``. Wait for the answering client's
        media as well, as the app does: its button becomes pressable only then.
        A BDIY took a call off hold on an ``unmute`` sent 85 ms after the
        answer's ack, but a BNC1 hw 200 acked one sent before the media flowed,
        kept ringing, and reported the call as missed (bticino_intercom#147).

        An ``ok`` ack does not prove the call was taken off hold: the cloud
        acks the command, not what the device did with it. On a BNC1, an
        ``unmute`` sent 661 ms before the ``incoming_call`` push was acked
        ``ok`` and dropped all the same; the device never reported
        ``accepted_call`` and the ring ended as ``missed_call``. Since a
        second ``unmute`` is refused, the ordering is the caller's to get
        right: hold the command until ``incoming_call`` has arrived and media
        flows, and treat ``accepted_call`` as the proof.

        Args:
            value: The player command. ``"unmute"`` takes a call off hold.
            session_id: The session it applies to. Defaults to the most recent
                one.
            wait_for_ack: Whether to wait for the ack before returning.
            timeout: How long to wait for it, in seconds.

        Returns:
            The ack, or ``None`` when not waiting for it. A refused command is
            returned rather than raised, as with `send_answer`.

        Raises:
            PyBticinoException: If there is no session, ``unmute`` was already
                sent on it, the socket closes first, or the ack does not arrive
                within the timeout.

        """
        if wait_for_ack:
            self._check_can_wait()
        resolved = self._resolve_session(session_id)
        if resolved is None:
            raise PyBticinoException("No active session to send a player command to")
        sid, session = resolved

        if value == "unmute" and sid in self._unmuted_sessions:
            err_msg = f"Session {sid} was already unmuted; a second unmute would mute the call again"
            raise PyBticinoException(err_msg)

        # Its own id, as the app sends: the command is a decision of its own and
        # not part of the answer it follows. It is also what the ack echoes.
        corr_id = str(next(self._correlation_ids))
        message = {
            "action": "rtc",
            "data": {"type": "player", "value": value},
            "session_id": sid,
            "tag_id": session.tag_id,
            "device_id": session.device_id,
            "correlation_id": corr_id,
        }

        ack_future: asyncio.Future[dict] | None = None
        if wait_for_ack:
            ack_future = asyncio.get_running_loop().create_future()
            self._pending_player_acks[corr_id] = ack_future
        if value == "unmute":
            self._unmuted_sessions.add(sid)

        try:
            await self._send(message)
            _LOGGER.info("Player %r sent for session %s", value, sid)
            if ack_future is None:
                return None
            ack = await asyncio.wait_for(ack_future, timeout=timeout)
        except BaseException as exc:
            # Not delivered, or not known to have been: allow another attempt
            # only when nothing can have reached the device.
            if value == "unmute" and not isinstance(exc, TimeoutError | asyncio.CancelledError):
                self._unmuted_sessions.discard(sid)
            if isinstance(exc, TimeoutError):
                err_msg = f"Timeout waiting for the ack of the player command on session {sid}"
                raise PyBticinoException(err_msg) from exc
            raise
        finally:
            if ack_future is not None and self._pending_player_acks.get(corr_id) is ack_future:
                del self._pending_player_acks[corr_id]

        if ack.get("error"):
            if value == "unmute":
                self._unmuted_sessions.discard(sid)
            _LOGGER.warning("Player %r on session %s refused: %s", value, sid, ack["error"])
        return ack

    async def refuse_call(self, session_id: str, offer_sdp: str) -> None:
        """Make a device that rings stop: take the call, and hang up.

        A BNC1 (2.03.11) acks a ``terminate`` for a call nobody has taken, and
        rings on for its 25 seconds. The same goes for an answer followed by a
        ``terminate``. It stops once an ``unmute`` has taken the call.

        Every other client stops ringing with the answer. As with `send_player`,
        call this after the device's ``incoming_call`` push.

        Args:
            session_id: The call to refuse.
            offer_sdp: The offer the device rings with.

        Raises:
            PyBticinoException: If a message cannot be sent, gets no ack, or is
                refused. A call that may have been taken is hung up all the same.

        """
        if session := self._sessions.get(session_id):
            session.ended = False  # Whoever refuses it may count it as over already.
        taken = True  # Also when no ack comes: the device may have the answer.
        try:
            ack = await self.send_answer(answer_without_media(offer_sdp), session_id=session_id)
            if ack and ack.get("error"):
                taken = False  # Somebody else may be talking on it.
                self.mark_session_ended(session_id)
                raise refusal(ack, "Answer")
            await asyncio.sleep(REFUSAL_UNMUTE_DELAY)
            ack = await self.send_player("unmute", session_id=session_id)
            if ack and ack.get("error"):
                raise refusal(ack, "Unmute")
            await asyncio.sleep(REFUSAL_HOLD)
        finally:
            if taken:
                await self.ensure_connected()  # It may have dropped meanwhile.
                await self.send_terminate(session_id)

    async def send_candidate(self, candidate: str, sdp_m_line_index: int, session_id: str | None = None) -> None:
        """Send an ICE candidate.

        Args:
            candidate: The ICE candidate string.
            sdp_m_line_index: The m-line index for the candidate.
            session_id: The session it belongs to. Defaults to the most recent one.

        Send candidates only once `send_answer` has returned. A candidate carries
        the session's correlation id, so its ack could be taken for the answer's
        while the answer is still waiting; and the device refuses a candidate
        that arrives before it has accepted the answer.

        """
        resolved = self._resolve_session(session_id)
        if resolved is None:
            raise PyBticinoException("No active session to send candidate to")
        sid, session = resolved

        message = {
            "action": "rtc",
            "data": {
                "type": "candidate",
                "ice_candidate": {
                    "sdp_m_line_index": sdp_m_line_index,
                    "candidate": candidate,
                },
            },
            "session_id": sid,
            "tag_id": session.tag_id,
            "device_id": session.device_id,
            "correlation_id": session.correlation_id,
        }
        await self._send(message)

    async def send_terminate(self, session_id: str | None = None) -> None:
        """Terminate a call session.

        Args:
            session_id: The session to terminate. Defaults to the most recent
                one. Other sessions, including the most recent, are left intact.

        An answer to this session still waiting for its ack fails here, before
        the terminate goes out: the terminate carries the session's correlation
        id, and its ack would otherwise be taken for the answer's.

        """
        resolved = self._resolve_session(session_id)
        if resolved is None:
            _LOGGER.debug("No active session to terminate (session_id=%s)", session_id)
            return
        sid, session = resolved

        if session.correlation_id:
            pending = self._pending_answer_acks.pop(str(session.correlation_id), None)
            if pending is not None and not pending.done():
                pending.set_exception(PyBticinoException(f"Session {sid} was terminated before the answer was acked"))

        await self._send(_terminate_message(sid, session.tag_id, session.device_id, session.correlation_id))
        _LOGGER.info("Terminate sent for session %s", sid)
        self._sessions.pop(sid, None)
        self._report_sessions()
        self._unmuted_sessions.discard(sid)
        if sid == self._session_id:
            self._session_id = None
            self._tag_id = None

    def set_session_from_push(
        self,
        session_id: str,
        tag_id: str,
        correlation_id: str,
        device_id: str,
    ) -> None:
        """Set session state from a push WS offer (incoming call).

        When a call comes in via the push WS, the session details are in
        the push event. This method sets them so send_answer/send_candidate
        can be used without first sending an offer.

        Args:
            session_id: From extra_params.session_id in the push event.
            tag_id: From extra_params.tag_id in the push event.
            correlation_id: From extra_params.correlation_id in the push event.
            device_id: The bridge MAC (extra_params.device_id).

        """
        # The push arrives in copies, also while the call is being answered.
        session = self._sessions.get(session_id) or _Session(None, None, None)
        session.tag_id = tag_id
        session.correlation_id = correlation_id
        session.device_id = device_id
        self._add_session(session_id, session)
        self._session_id = session_id
        self._tag_id = tag_id
        self._correlation_id = correlation_id
        self._device_id = device_id
        _LOGGER.debug(
            "Session set from push: session_id=%s, device_id=%s",
            session_id,
            device_id,
        )
