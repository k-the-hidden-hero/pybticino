"""What the push and the signaling WebSocket connections have in common."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
import socket
import ssl
from typing import Any

import websockets
from websockets.protocol import State

from .auth import AuthHandler
from .exceptions import PyBticinoException

# A dead connection is noticed after about two minutes: one of silence, then
# six unanswered probes. TCP_KEEPALIVE is what macOS calls TCP_KEEPIDLE. Linux
# sends no probes while data waits to be acknowledged, and can go on for 15
# minutes then: TCP_USER_TIMEOUT, in milliseconds, is its limit for that.
_KEEPALIVE_OPTIONS = (
    ("TCP_KEEPIDLE", 60),
    ("TCP_KEEPALIVE", 60),
    ("TCP_KEEPINTVL", 10),
    ("TCP_KEEPCNT", 6),
    ("TCP_USER_TIMEOUT", 120_000),
)

_TOKEN_ERROR_CODES = (2, 3)  # invalid access token, access token expired


async def open_websocket(url: str) -> websockets.ClientConnection:
    """Open a WebSocket to the Netatmo cloud that notices when it is dead.

    WebSocket pings stay off: like the official app, this client sends none,
    and with them the server dropped the connection after about ten minutes.
    TCP keepalive does the job below the WebSocket, where the server's
    application never sees it. Without it, a connection cut by a router
    restart looks open for ever and no push arrives on it.
    """
    # The context reads the CA bundle from disk, so build it off the loop.
    ssl_context = await asyncio.get_running_loop().run_in_executor(None, ssl.create_default_context)
    connection = await websockets.connect(
        url,
        ssl=ssl_context,
        open_timeout=30,
        close_timeout=10,
        ping_interval=None,
        ping_timeout=None,
    )
    _enable_keepalive(connection.transport.get_extra_info("socket"))
    return connection


async def close_websocket(listener: asyncio.Task[None] | None, ws: websockets.ClientConnection | None) -> None:
    """Stop the listener of a connection and close its socket.

    The socket is closed also when the calling task is cancelled meanwhile. A
    callback that disconnects runs in the listener itself, which must not wait
    for its own end: the closed socket ends it.
    """
    try:
        if listener and not listener.done() and listener is not asyncio.current_task():
            listener.cancel()
            await asyncio.wait({listener})  # raises only if this task is cancelled
    finally:
        if ws and ws.state != State.CLOSED:
            with suppress(websockets.exceptions.WebSocketException):
                await ws.close()


def _enable_keepalive(sock: socket.socket) -> None:
    """Have the operating system probe an idle connection."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in _KEEPALIVE_OPTIONS:
        if (option := getattr(socket, name, None)) is not None:
            sock.setsockopt(socket.IPPROTO_TCP, option, value)


async def subscribe(auth_handler: AuthHandler, exchange: Callable[[str], Awaitable[dict[str, Any]]]) -> None:
    """Subscribe, renewing the access token once if the cloud refuses it.

    Args:
        auth_handler: Where the token comes from.
        exchange: Sends the subscription with the given token and returns the
            cloud's response.

    Raises:
        PyBticinoException: If the cloud refuses the subscription. Also when
            it refuses the renewed token: the login behind that token worked,
            so the credentials are good and the caller can try again later.

    """
    token = await auth_handler.get_access_token()
    response = await exchange(token)
    if response.get("status") == "ok":
        return
    if _is_token_error(response.get("error")):
        token = await auth_handler.get_access_token(rejected_token=token)
        response = await exchange(token)
        if response.get("status") == "ok":
            return
    raise refusal(response, "Subscription")


def refusal(response: dict[str, Any], what: str) -> PyBticinoException:
    """Return the exception for a WebSocket response that refuses a message."""
    return PyBticinoException(f"{what} refused: {response.get('error') or response}")


def _is_token_error(error: Any) -> bool:
    return isinstance(error, dict) and error.get("code") in _TOKEN_ERROR_CODES
