"""Python library for interacting with the BTicino/Netatmo API."""

from importlib.metadata import PackageNotFoundError, version

from .account import AsyncAccount
from .auth import AuthHandler
from .exceptions import ApiError, AuthError, PyBticinoException
from .fcm import FcmClient
from .models import Event, Home, Module
from .signaling import SessionHandler, SignalingClient
from .websocket import WebsocketClient

try:
    __version__ = version("pybticino")
except PackageNotFoundError:  # Used from a checkout, without installing it.
    __version__ = "unknown"

__all__ = [
    "ApiError",
    "AsyncAccount",
    "AuthError",
    "AuthHandler",
    "Event",
    "FcmClient",
    "Home",
    "Module",
    "PyBticinoException",
    "SessionHandler",
    "SignalingClient",
    "WebsocketClient",
    "__version__",
]
