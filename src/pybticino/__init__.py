"""Python library for interacting with the BTicino/Netatmo API."""

from importlib.metadata import version

from .account import AsyncAccount
from .auth import AuthHandler
from .exceptions import ApiError, AuthError, PyBticinoException
from .models import Event, Home, Module
from .signaling import SessionHandler, SignalingClient
from .websocket import WebsocketClient

__version__ = version("pybticino")

__all__ = [
    "ApiError",
    "AsyncAccount",
    "AuthError",
    "AuthHandler",
    "Event",
    "Home",
    "Module",
    "PyBticinoException",
    "SessionHandler",
    "SignalingClient",
    "WebsocketClient",
    "__version__",
]
