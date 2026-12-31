"""The pushes that the cloud sends only to phones.

An EasyKit (BDIY), a Classe 300 EOS (BNCX), an HDL Audio Connect (BPAC) and a
BNC1 of hardware version 200 send the offer of an incoming call only through
Firebase Cloud Messaging (FCM), and never on the push WebSocket. To get it, this
client registers with Google and with the cloud as one more Android phone that
has the Home + Security app.

An Android device needs no Firebase API key for that. A browser's registration
would not do: Google leaves the call out of the pushes it sends to one.
"""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
import json
import logging
import time
from typing import Any

import aiohttp
from firebase_messaging import FcmPushClient, FcmPushClientConfig, FcmRegisterConfig
from firebase_messaging.const import GCM_CHECKIN_URL, GCM_REGISTER_URL
from firebase_messaging.proto.android_checkin_pb2 import DEVICE_ANDROID_OS
from firebase_messaging.proto.checkin_pb2 import AndroidCheckinRequest, AndroidCheckinResponse
from firebase_messaging.proto.mcs_pb2 import DataMessageStanza

from ._log import without_link_keys
from .account import AsyncAccount
from .const import DEFAULT_APP_VERSION, DEFAULT_BUILD_NUMBER
from .exceptions import ApiError, AuthError, PyBticinoException

_LOGGER = logging.getLogger(__name__)

# The Home + Security app: its package, the fingerprint of the certificate it
# is signed with, and the Firebase project that sends its pushes.
_PACKAGE = "com.netatmo.camera"
_CERTIFICATE = "cdaf5d982a79b76743546599a87f7c45bac269d8"
_FIREBASE = FcmRegisterConfig(
    project_id="security-7228d",
    app_id="1:514810499773:android:ed5e6854097137cb",
    api_key="",  # Required here, and used only to register a browser.
    messaging_sender_id="514810499773",
)

RETRY_DELAY_MIN = 5
RETRY_DELAY_MAX = 300
STABLE_SECONDS = 120  # A connection that lasted this long was not a failed attempt.
LOGIN_TIMEOUT = 30  # firebase-messaging notices a dead connection only after the login.

# Google often refuses the first registrations of a device it has just met.
REGISTER_ATTEMPTS = 5
REGISTER_RETRY_DELAY = 2

# Google keeps the pushes while the client is away. A call rings for 30 s.
MAX_PUSH_AGE = 30
# Pushes queued while away arrive together right after login (82 ms measured
# between offer and rescind). Hold a queued offer briefly so a rescind or
# terminate right behind it cancels it before a finished ring is announced.
QUEUED_OFFER_DELAY = 1

HTTP_TIMEOUT = aiohttp.ClientTimeout(total=15)


class _Connection(FcmPushClient):
    """A push connection as an Android phone has it, that ends at its first error.

    A phone gets its pushes in clear text, a browser gets them encrypted. And
    firebase-messaging 0.4.5 keeps the event loop busy while it repairs a dead
    connection, so `FcmClient` opens a new one instead.
    """

    async def _handle_message(self, msg: Any) -> None:
        if isinstance(msg, DataMessageStanza):
            await self.callback(msg)  # type: ignore[call-arg, arg-type, func-returns-value, misc]
        await super()._handle_message(msg)  # which tells Google that it arrived

    def _handle_data_message(self, msg: DataMessageStanza) -> None:
        """Do not decrypt it: `_handle_message` has read it already."""

    async def _receive_msg(self) -> Any:
        try:
            return await super()._receive_msg()
        except (OSError, EOFError):
            await self._reset()
            return None

    async def _reset(self) -> None:
        _LOGGER.debug("Google ended the push connection")
        self._terminate()


class FcmClient:
    """Receives the offers of incoming calls that the cloud sends only to phones."""

    def __init__(
        self,
        account: AsyncAccount,
        device_name: str,
        message_callback: Callable[[dict[str, Any]], Awaitable[None]],
        registration: dict[str, Any] | None = None,
        on_registered: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Initialize the client.

        Args:
            account: The account whose calls to receive.
            device_name: What the cloud calls this phone.
            message_callback: Async callback for each offer, and for the
                rescind or terminate that follows it. It gets a dict like the
                one of the push WebSocket, with ``push_type`` and
                ``extra_params``. A bridge that sends its calls on both makes
                every one arrive twice.
            registration: What `on_registered` was last called with. Without
                it, the account gets a new phone at every start.
                Two clients must not share one: Google gives the pushes only
                to the last that connected, and does not tell the other.
            on_registered: Called with the registration when it is new, as a
                JSON-serializable dict. When the client is no longer needed,
                give its ``fcm_token`` to `AsyncAccount.async_drop_push_context`.

        """
        self._account = account
        self._device_name = device_name
        self._message_callback = message_callback
        self._registration = registration
        self._on_registered = on_registered
        # What Google knows this phone by. Kept also while it refuses to register
        # it: a new device at every attempt would be refused for being new.
        self._device: tuple[str | None, str | None] = (None, None)
        if registration:
            gcm = registration["credentials"]["gcm"]
            self._device = (gcm["android_id"], gcm["security_token"])
        self._known_to_cloud = False
        self._listening_since = 0.0
        self._pending_offers: dict[str, asyncio.Task[None]] = {}

    async def run(self) -> None:
        """Receive pushes until cancelled, on one connection after the other.

        Raises:
            AuthError: If the cloud rejects the username and password.

        """
        delay = RETRY_DELAY_MIN
        while True:
            started = time.monotonic()
            try:
                await self._register()
                await self._listen()
            except AuthError:
                raise
            except Exception as err:  # Whatever it was, calls must arrive again later.
                _LOGGER.warning("Cannot receive calls as a phone: %s", str(err) or type(err).__name__)
            if time.monotonic() - started >= STABLE_SECONDS:
                delay = RETRY_DELAY_MIN
                continue
            await asyncio.sleep(delay)
            delay = min(delay * 2, RETRY_DELAY_MAX)

    async def _register(self) -> None:
        """Make sure that Google and the cloud know this phone."""
        session = await self._account.auth_handler._get_session()
        self._device = android_id, security_token = await _check_in(session, *self._device)
        if self._registration is None or android_id != self._registration["credentials"]["gcm"]["android_id"]:
            replaced = self._registration
            self._registration = {
                "fcm_token": await _request_token(session, android_id, security_token),
                "credentials": {
                    "gcm": {"android_id": android_id, "security_token": security_token, "app_id": _PACKAGE}
                },
            }
            self._known_to_cloud = False
            if self._on_registered:
                self._on_registered(self._registration)
            if replaced:
                with suppress(ApiError):  # Or it would stay on the account for good.
                    await self._account.async_drop_push_context(replaced["fcm_token"])
        if not self._known_to_cloud:
            await self._account.async_add_push_context(self._registration["fcm_token"], self._device_name)
            self._known_to_cloud = True
            _LOGGER.info("Registered to receive calls as a phone")

    async def _listen(self) -> None:
        """Receive pushes on one connection, until it ends."""
        assert self._registration is not None  # noqa: S101  # _register saw to it
        connection = _Connection(
            self._on_push,  # type: ignore[arg-type]  # _Connection gives it the push as it is
            _FIREBASE,
            self._registration["credentials"],
            config=FcmPushClientConfig(
                abort_on_sequential_error_count=None, connection_retry_count=1, log_warn_limit=None
            ),
        )
        self._listening_since = time.time()
        await connection.start()
        try:
            ended, _ = await asyncio.wait(connection.tasks, timeout=LOGIN_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
            if not ended:
                if not connection.is_started():
                    raise PyBticinoException("Google does not answer the login")
                await asyncio.wait(connection.tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if connection.writer:
                # Google does not answer a polite close: it would take 30 s.
                connection.writer.transport.abort()
            for task in connection.tasks:
                task.cancel()
            await asyncio.gather(*connection.tasks, return_exceptions=True)
            for pending in self._pending_offers.values():
                pending.cancel()
            await asyncio.gather(*self._pending_offers.values(), return_exceptions=True)
            self._pending_offers.clear()

    async def _on_push(self, push: DataMessageStanza) -> None:
        """Hand a push to the caller, if it is about a call that can still ring."""
        data = {item.key: item.value for item in push.app_data}
        push_type = data.get("push_type", "")
        if not push_type.endswith("-rtc"):
            return  # The push WebSocket brings it too.
        sent = push.sent / 1000
        age = time.time() - sent
        if age > MAX_PUSH_AGE:
            if sent < self._listening_since:
                _LOGGER.debug("Ignoring a call sent %d s ago, while this client was away", age)
            else:
                _LOGGER.warning(
                    "Ignoring a call sent %d s ago. If they all are, the clock of this system is wrong", age
                )
            return
        try:
            extra_params = json.loads(data["extra_params"])
            message = {"push_type": push_type, "extra_params": extra_params}
            action = (extra_params.get("data") or {}).get("type")
            session_id = extra_params.get("session_id")
        except Exception:
            _LOGGER.exception("Error handling a phone push")
            return

        _LOGGER.debug("Phone push received: %s", without_link_keys(message))
        if sent < self._listening_since and action == "offer" and session_id:
            if session_id not in self._pending_offers:
                self._pending_offers[session_id] = asyncio.create_task(self._deliver_after_delay(session_id, message))
            return
        if (
            action in ("rescind", "terminate")
            and session_id
            and (pending := self._pending_offers.pop(session_id, None))
        ):
            pending.cancel()
            _LOGGER.debug("Dropping queued offer for session %s (%s arrived)", session_id, action)
        await self._deliver(message)

    async def _deliver_after_delay(self, session_id: str, message: dict[str, Any]) -> None:
        """Deliver a queued offer once a rescind right behind it has had time to arrive."""
        try:
            await asyncio.sleep(QUEUED_OFFER_DELAY)
        finally:
            self._pending_offers.pop(session_id, None)
        await self._deliver(message)

    async def _deliver(self, message: dict[str, Any]) -> None:
        """Hand one parsed push to the caller."""
        try:
            await self._message_callback(message)
        except Exception:
            _LOGGER.exception("Error handling a phone push")


async def _check_in(
    session: aiohttp.ClientSession, android_id: str | None = None, security_token: str | None = None
) -> tuple[str, str]:
    """Check a device in with Google and return its id and secret.

    They are new ones without an id, or when Google does not know it any more.
    """
    request = AndroidCheckinRequest(
        user_serial_number=0, version=3, id=int(android_id or 0), security_token=int(security_token or 0)
    )
    request.checkin.type = DEVICE_ANDROID_OS
    headers = {"Content-Type": "application/x-protobuf"}
    async with session.post(
        GCM_CHECKIN_URL, data=request.SerializeToString(), headers=headers, timeout=HTTP_TIMEOUT
    ) as resp:
        if resp.status == 401 and android_id:
            return await _check_in(session)
        resp.raise_for_status()
        device = AndroidCheckinResponse.FromString(await resp.read())
    return str(device.android_id), str(device.security_token)


async def _request_token(session: aiohttp.ClientSession, android_id: str, security_token: str) -> str:
    """Return the token that the cloud's pushes to this device are sent to."""
    headers = {
        "Authorization": f"AidLogin {android_id}:{security_token}",
        "app": _PACKAGE,
        "User-Agent": "Android-GCM/1.5",
    }
    body = {
        "app": _PACKAGE,
        "sender": _FIREBASE.messaging_sender_id,
        "device": android_id,
        "cert": _CERTIFICATE,
        "app_ver": DEFAULT_BUILD_NUMBER,
        "X-app_ver_name": DEFAULT_APP_VERSION,
        "gcm_ver": "221808000",
        "X-osv": "33",
        "X-subtype": _FIREBASE.messaging_sender_id,
        "X-gmp_app_id": _FIREBASE.app_id,
        "X-scope": "*",
    }
    reply = ""
    for attempt in range(REGISTER_ATTEMPTS):
        if attempt:
            await asyncio.sleep(REGISTER_RETRY_DELAY)
        async with session.post(GCM_REGISTER_URL, headers=headers, data=body, timeout=HTTP_TIMEOUT) as resp:
            reply = (await resp.text()).strip()
        if reply.startswith("token="):
            return reply.removeprefix("token=")
    err_msg = f"Google refused to register the phone: {reply}"
    raise PyBticinoException(err_msg)
