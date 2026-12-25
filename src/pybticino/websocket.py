"""WebSocket client for receiving push notifications."""

import asyncio
from collections.abc import Awaitable, Callable
import inspect
import json
import logging
from typing import Any

import websockets
from websockets.protocol import State  # Added for state checking

from ._connection import open_websocket, subscribe
from ._log import without_link_keys
from .auth import AuthHandler
from .const import DEFAULT_APP_VERSION, DEFAULT_PLATFORM, PUSH_WS_URL
from .exceptions import ApiError, AuthError, PyBticinoException

_LOGGER = logging.getLogger(__name__)


class WebsocketClient:
    """Handles the WebSocket connection for receiving real-time push notifications.

    This client connects to the BTicino WebSocket endpoint, authenticates using
    an `AuthHandler`, subscribes to updates, and invokes a user-provided
    asynchronous callback function for each received message. It includes
    automatic reconnection logic.

    Attributes:
        _auth_handler (AuthHandler): Instance used for authentication.
        _message_callback (Callable): Async function called with received messages.
        _app_version (str): Application version string.
        _platform (str): Platform identifier string.
        _websocket (Optional[websockets.ClientConnection]): The active WebSocket connection.
        _listener_task (Optional[asyncio.Task]): The task running the message listener loop.
        _is_running (bool): Flag indicating if the client is actively running/connecting.
        _connection_lock (asyncio.Lock): Lock to prevent race conditions during
                                         connect/disconnect operations.

    """

    def __init__(
        self,
        auth_handler: AuthHandler,
        message_callback: Callable[[dict[str, Any]], Awaitable[None]],
        app_version: str = DEFAULT_APP_VERSION,
        platform: str = DEFAULT_PLATFORM,
    ) -> None:
        """Initialize the WebSocket client.

        Args:
            auth_handler (AuthHandler): An initialized and authenticated
                                        `AuthHandler` instance.
            message_callback (Callable[[dict[str, Any]], Awaitable[None]]):
                An asynchronous function that will be called with each decoded
                JSON message received from the WebSocket.
            app_version (str): The application version string. Defaults to
                               `DEFAULT_APP_VERSION`.
            platform (str): The platform identifier string. Defaults to
                            `DEFAULT_PLATFORM`.

        Raises:
            TypeError: If `auth_handler` is not an instance of `AuthHandler` or
                       if `message_callback` is not an async function.

        """
        if not isinstance(auth_handler, AuthHandler):
            err_msg = "auth_handler must be an instance of AuthHandler"
            raise TypeError(err_msg)
        if not inspect.iscoroutinefunction(message_callback):
            err_msg = "message_callback must be an async function"
            raise TypeError(err_msg)

        self._auth_handler = auth_handler
        self._message_callback = message_callback
        self._app_version = app_version
        self._platform = platform
        self._websocket: websockets.ClientConnection | None = None  # Updated type hint
        self._listener_task: asyncio.Task | None = None
        self._is_running = False
        # One per run_forever() call, so that a stopped loop never takes the
        # start of the next one for its own. Set: no loop is running.
        self._run_forever_stop = asyncio.Event()
        self._run_forever_stop.set()
        self._connection_lock = asyncio.Lock()  # Lock to prevent concurrent connect/disconnect

    def get_listener_task(self) -> asyncio.Task | None:
        """Return the internal listener task, if active."""
        return self._listener_task

    async def _subscribe(self) -> None:
        """Send the subscription message after connecting to the WebSocket.

        This method constructs and sends the JSON payload required to start
        receiving push notifications. It waits for an 'ok' status response.
        If the cloud refuses the access token, it is renewed once.

        Raises:
            PyBticinoException: If the WebSocket is not connected, if a timeout
                                occurs waiting for the response, or if the
                                server returns a non-ok status.
            AuthError: If the cloud rejects the username and password.
            ApiError: If a token cannot be obtained.
            websockets.exceptions.ConnectionClosed: If the connection closes
                                                    during subscription.

        """
        if not self._websocket:
            err_msg = "WebSocket connection not established."
            raise PyBticinoException(err_msg)
        await subscribe(self._auth_handler, self._exchange_subscribe)
        _LOGGER.info("WebSocket subscription successful.")

    async def _exchange_subscribe(self, access_token: str) -> dict[str, Any]:
        """Send a subscription and return the response, before the listener starts."""
        assert self._websocket is not None  # noqa: S101  # _subscribe checked
        await self._websocket.send(self._subscribe_message(access_token))
        try:
            response = json.loads(await asyncio.wait_for(self._websocket.recv(), timeout=30))
        except TimeoutError as err:
            err_msg = "Timeout waiting for WebSocket subscription response."
            raise PyBticinoException(err_msg) from err
        _LOGGER.debug("Subscription response: %s", response)
        return response

    def _subscribe_message(self, access_token: str) -> str:
        """Return the message that subscribes this connection to the pushes."""
        return json.dumps(
            {
                "action": "Subscribe",
                "access_token": access_token,
                "app_type": "app_camera",
                "platform": self._platform,
                "version": self._app_version,
            }
        )

    async def _listen(self) -> None:
        """Continuously listen for incoming messages on the WebSocket connection.

        This method runs an `async for` loop over the WebSocket connection.
        For each received message, it attempts to decode it as JSON and passes
        it to the `_message_callback` provided during initialization.

        It handles JSON decoding errors and exceptions raised by the callback.
        The loop terminates when the WebSocket connection is closed.

        Raises:
            websockets.exceptions.ConnectionClosedError: If the connection closes
                                                         unexpectedly with an error.
                                                         (ConnectionClosedOK is handled gracefully).
            asyncio.CancelledError: If the listening task is cancelled.
            Exception: Any other unexpected error during the listening loop.

        """
        # Ensure connection exists and is not closed before starting to listen
        if not self._websocket or self._websocket.state == State.CLOSED:  # Use state check
            _LOGGER.error("Cannot listen, WebSocket is not connected or is closed.")
            return

        _LOGGER.info("Starting WebSocket listener loop...")
        # Rely on the async for loop raising ConnectionClosed* exceptions
        # when the connection terminates, instead of explicit .closed checks.
        try:
            _LOGGER.debug("_listen: Entering async for message loop...")
            async for message_raw in self._websocket:
                # Inner try/except handles errors *during* processing of a single message
                try:
                    message = json.loads(message_raw)
                    _LOGGER.debug("Push received: %s", without_link_keys(message))
                    # Process the message - Call the user-provided callback
                    # We assume the callback handles different message types if needed
                    await self._message_callback(message)
                except json.JSONDecodeError:
                    _LOGGER.warning(
                        "Received non-JSON WebSocket message: %s",
                        message_raw,
                    )
                except Exception:  # Catches errors in the callback
                    _LOGGER.exception(
                        "Error processing WebSocket message in callback",
                    )
            # End of the async for loop

        # Specific handling for connection closure exceptions or other errors during iteration.
        # These except/else/finally blocks belong to the try block wrapping the async for loop.
        except websockets.exceptions.ConnectionClosedOK as e:
            _LOGGER.info(
                "WebSocket connection closed normally (code=%s, reason='%s').",
                e.code,
                e.reason or "No reason given",
            )
            # Don't re-raise, this is a clean closure
        except websockets.exceptions.ConnectionClosedError as e:
            _LOGGER.warning(
                "WebSocket connection closed with error (code=%s, reason='%s').",
                e.code,
                e.reason or "No reason given",
            )
            raise  # Re-raise ConnectionClosedError to trigger reconnection in run_forever
        except asyncio.CancelledError:
            _LOGGER.info("WebSocket listener task cancelled.")
            raise  # Propagate cancellation
        except Exception:
            # Catch any other unexpected error during the listener loop or its finalization
            _LOGGER.exception("Unexpected error caught in listener loop")
            raise  # Re-raise other exceptions to trigger reconnection
        else:
            _LOGGER.info(
                "_listen: Async for loop finished without exceptions.",
            )  # Log normal loop exit
        finally:
            _LOGGER.info("WebSocket listener loop finished.")
            # Do not set self._is_running = False here

    async def resubscribe(self) -> None:
        """Send another Subscribe message, with the current token, on the open connection.

        Kept for older clients, such as the 2.0 releases of the Home Assistant
        integration. The server keeps the subscriptions
        already made on it, so from then on every push arrives once more,
        until the connection closes. To move to a fresh token without that,
        connect a second client and disconnect this one once it has
        subscribed (see docs/websocket-events.md).

        Note: This only sends the message — it does NOT wait for a response,
        because the listener loop is already consuming recv(). The server's
        response will arrive as a message in the listener and be ignored.

        Raises:
            PyBticinoException: If no active connection or send fails.

        """
        if not self._websocket or not self._is_running:
            err_msg = "Cannot resubscribe: no active WebSocket connection."
            raise PyBticinoException(err_msg)

        try:
            access_token = await self._auth_handler.get_access_token()
            _LOGGER.info("Re-subscribing with fresh token on existing connection...")
            await self._websocket.send(self._subscribe_message(access_token))
            _LOGGER.info("Re-subscribe message sent successfully.")
        except Exception as e:
            err_msg = f"Re-subscribe failed: {e}"
            raise PyBticinoException(err_msg) from e

    async def connect(self) -> None:
        """Establish the WebSocket connection, subscribe, and start listening.

        Connects to the WebSocket server, sends the subscription message,
        and creates a background task to listen for incoming messages.
        Uses a lock to prevent concurrent connection attempts. A connection
        that is still open is closed first: left open, it would deliver every
        push a second time.

        Raises when `run_forever()` is active: it makes its own connections,
        and would take the new one for a stop.

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If a token cannot be obtained.
            PyBticinoException: If connection or subscription fails for any
                                other reason. Wraps underlying exceptions like
                                `websockets.exceptions` and `TimeoutError`.

        """
        if not self._run_forever_stop.is_set():
            err_msg = "run_forever is active and keeps the client connected."
            raise PyBticinoException(err_msg)
        await self._connect()

    async def _connect(self) -> None:
        """Connect as `connect()` describes."""
        async with self._connection_lock:
            if self._websocket:
                _LOGGER.warning("WebSocket client is already connected. Replacing the connection.")
                await self._close_connection()

            self._is_running = True  # Mark as attempting to run
            _LOGGER.info("Connecting to %s", PUSH_WS_URL)
            try:
                self._websocket = await open_websocket(PUSH_WS_URL)
                await self._subscribe()
                self._listener_task = asyncio.create_task(self._listen())
                _LOGGER.info("WebSocket connected, listener started.")
            except BaseException as err:
                await self._close_connection()
                if isinstance(err, AuthError | ApiError) or not isinstance(err, Exception):
                    raise  # typed errors as they are, and cancellation
                err_msg = f"WebSocket connection/subscription failed: {str(err) or type(err).__name__}"
                raise PyBticinoException(err_msg) from err

    async def disconnect(self) -> None:
        """Disconnect the WebSocket client gracefully.

        Cancels the listener task and closes the WebSocket connection.
        Uses a lock to prevent concurrent disconnect operations.
        """
        await self._disconnect(stop_run_forever=True)

    async def _disconnect(self, *, stop_run_forever: bool) -> None:
        """Close the current connection, optionally stopping ``run_forever``."""
        if stop_run_forever:
            self._run_forever_stop.set()

        async with self._connection_lock:
            if not self._is_running and not self._websocket:
                _LOGGER.info("WebSocket client already disconnected.")
                return

            _LOGGER.info("Disconnecting WebSocket client...")
            await self._close_connection()

    async def _close_connection(self) -> None:
        """Stop the listener and close the socket (caller holds the lock)."""
        self._is_running = False  # Signal intent to stop

        if self._listener_task and not self._listener_task.done():
            self._listener_task.cancel()
            await asyncio.wait({self._listener_task})  # raises only if this task is cancelled
        self._listener_task = None

        ws = self._websocket  # Keep a local reference
        self._websocket = None  # Clear instance reference immediately
        if ws and ws.state != State.CLOSED:
            try:
                await ws.close()
                _LOGGER.info("WebSocket connection closed.")
            except websockets.exceptions.WebSocketException as e:
                _LOGGER.warning("Error closing WebSocket connection: %s", e)

    async def run_forever(self, reconnect_delay: int = 30) -> None:
        """Connect and maintain the WebSocket connection indefinitely.

        This method runs a loop that attempts to `connect()`. If the connection
        drops (indicated by the listener task ending or an error during connection),
        it waits for `reconnect_delay` seconds before attempting to `disconnect()`
        cleanly and then `connect()` again.

        This method typically runs forever until the client is explicitly stopped
        (e.g., by cancelling the task running this method or calling `disconnect`
        from another task).

        Args:
            reconnect_delay (int): The number of seconds to wait before attempting
                                   to reconnect after a disconnection. Defaults to 30.

        Raises:
            AuthError: If the cloud rejects the username and password. The loop
                       ends then.

        """
        if not self._run_forever_stop.is_set():
            err_msg = "WebSocket client run_forever loop is already active."
            raise PyBticinoException(err_msg)

        _LOGGER.info("Starting WebSocket client run_forever loop...")
        stop = self._run_forever_stop = asyncio.Event()

        while not stop.is_set():
            listener_task_completed_cleanly = False
            try:
                # Attempt to connect (includes subscription and starting listener)
                # _connect() will raise exceptions on failure
                await self._connect()

                # If connect succeeds, the listener task is running.
                # Wait until the listener task completes or is cancelled.
                if self._listener_task:
                    # Wait for the listener task to finish.
                    # This will raise exceptions if the task failed (e.g., ConnectionClosedError)
                    # or CancelledError if the task was cancelled externally.
                    await self._listener_task
                    # If await completes without exception, the listener finished cleanly.
                    _LOGGER.info("Listener task finished cleanly.")
                    listener_task_completed_cleanly = True
                    # Assume clean finish means server closed, try reconnect.

            except asyncio.CancelledError:
                _LOGGER.info("run_forever loop cancelled.")
                if stop.is_set():
                    break
                stop.set()
                await self._disconnect(stop_run_forever=False)
                raise
            except AuthError:
                stop.set()
                raise  # The password is wrong: trying it again cannot help.
            except (PyBticinoException, websockets.exceptions.WebSocketException) as e:
                # Specific connection/protocol errors during connect or listen
                _LOGGER.warning(
                    "WebSocket connection/protocol error: %s. Retrying in %d seconds...",
                    e,
                    reconnect_delay,
                )
            except Exception:
                # Catch-all for other unexpected errors
                _LOGGER.exception(
                    "Unexpected error in run_forever loop. Retrying in %d seconds...",
                    reconnect_delay,
                )

            # --- Reconnection Logic ---
            # If the loop didn't break (due to cancellation) and we are still running,
            # attempt reconnect after delay.
            if not stop.is_set():
                if listener_task_completed_cleanly:
                    _LOGGER.info("Listener finished cleanly, attempting reconnect.")
                # else: Error occurred, already logged above.

                _LOGGER.info("Attempting WebSocket reconnection...")
                # Ensure clean state before retry, disconnect handles listener cancellation
                await self._disconnect(stop_run_forever=False)
                _LOGGER.info(
                    "Waiting %d seconds before reconnect attempt...",
                    reconnect_delay,
                )
                try:
                    await asyncio.wait_for(
                        stop.wait(),
                        timeout=reconnect_delay,
                    )
                except TimeoutError:
                    pass
                except asyncio.CancelledError:
                    _LOGGER.info(
                        "Reconnect delay interrupted by cancellation. Exiting loop.",
                    )
                    stop.set()
                    await self._disconnect(stop_run_forever=False)
                    raise
            else:
                _LOGGER.info("run_forever loop exiting because it was stopped.")

        _LOGGER.info("WebSocket client run_forever loop finished.")
