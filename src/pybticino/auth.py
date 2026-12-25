"""Async Authentication handler for pybticino."""

import asyncio
from collections.abc import Awaitable, Callable
import json
import logging
import time
from typing import Any

import aiohttp

from .const import (
    BASE_URL,
    DEFAULT_APP_VERSION,
    DEFAULT_SCOPE,
    TOKEN_ENDPOINT,
    get_client_id,
    get_client_secret,
)
from .exceptions import ApiError, AuthError, PyBticinoException

_LOGGER = logging.getLogger(__name__)

_MIN_TOKEN_LIFETIME = 120  # seconds


class AuthHandler:
    """Handles asynchronous authentication and token management for the BTicino API.

    This class manages the OAuth2 password grant flow to obtain access and
    refresh tokens. It automatically handles token expiration and refreshing.
    It uses an `aiohttp.ClientSession` for making HTTP requests.

    Attributes:
        _username (str): The user's email address for authentication.
        _password (str): The user's password for authentication.
        _client_id (str): The client ID for the API application.
        _client_secret (str): The client secret for the API application.
        _scope (str): The requested scope for the access token.
        _app_version (str): The application version string sent during auth.
        _access_token (Optional[str]): The current access token.
        _refresh_token (Optional[str]): The current refresh token.
        _token_expires_at (Optional[float]): The timestamp when the access token expires.
        _session (Optional[aiohttp.ClientSession]): The HTTP client session.
        _managed_session (bool): True if the session was created internally and should
                                 be closed by this handler, False otherwise.

    """

    def __init__(
        self,
        username: str,
        password: str,
        scope: str = DEFAULT_SCOPE,
        app_version: str = DEFAULT_APP_VERSION,
        session: aiohttp.ClientSession | None = None,
        token_callback: Callable[[dict], Awaitable[None]] | None = None,
    ) -> None:
        """Initialize the asynchronous authentication handler.

        Args:
            username (str): The user's email address (BTicino/Netatmo account).
            password (str): The user's password.
            scope (str): The requested OAuth scope. Defaults to `DEFAULT_SCOPE`.
            app_version (str): The application version string. Defaults to
                               `DEFAULT_APP_VERSION`.
            session (Optional[aiohttp.ClientSession]): An optional existing
                `aiohttp.ClientSession` to use for requests. If None, a new
                session will be created and managed internally.
            token_callback: An optional async callback invoked whenever tokens
                change (after authentication or refresh). Receives a dict with
                keys: access_token, refresh_token, expires_at. Useful for
                persisting tokens across restarts.

        """
        self._username = username
        self._password = password
        self._client_id = get_client_id()
        self._client_secret = get_client_secret()
        self._scope = scope
        self._app_version = app_version
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._token_expires_at: float | None = None
        self._token_callback = token_callback
        # Use provided session or create a new one
        self._session = session
        self._managed_session = session is None  # Flag to know if we should close the session
        self._token_lock = asyncio.Lock()  # One login or refresh at a time

    async def _get_session(self) -> aiohttp.ClientSession:
        """Get the current `aiohttp.ClientSession` or create one if needed.

        If a session was provided during initialization, it will be returned.
        Otherwise, if no session exists or the existing one is closed, a new
        session is created and marked as managed by this handler.

        Returns:
            aiohttp.ClientSession: The active client session.

        """
        if self._session is None or self._session.closed:
            _LOGGER.debug("Creating new aiohttp ClientSession for AuthHandler.")
            self._session = aiohttp.ClientSession()
            self._managed_session = True  # We created it, so we manage it
        return self._session

    async def close_session(self) -> None:
        """Close the `aiohttp.ClientSession` if it was created internally.

        If the session was provided externally during initialization, this method
        does nothing.
        """
        if self._session and not self._session.closed and self._managed_session:
            await self._session.close()
            self._session = None
            _LOGGER.debug("Managed aiohttp session closed by AuthHandler.")
        elif self._session and not self._managed_session:
            _LOGGER.debug("Session provided externally, not closing.")

    def set_tokens(
        self,
        access_token: str,
        refresh_token: str,
        expires_at: float | None = None,
    ) -> None:
        """Inject existing tokens, e.g. restored from persistent storage.

        This allows callers to restore a previous session without performing
        a full username/password authentication.

        Args:
            access_token: A previously obtained access token.
            refresh_token: A previously obtained refresh token.
            expires_at: The timestamp when the access token expires.
                If None, the token will be considered expired and a refresh
                will be attempted on the next get_access_token() call.

        """
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._token_expires_at = expires_at
        _LOGGER.debug("Tokens injected via set_tokens (expires_at=%s)", expires_at)

    async def _notify_token_change(self) -> None:
        """Call the token_callback if one was provided.

        Never with the token lock held: the callback may ask for the token. Two
        calls can overlap when the first is slow, the later one with the newer
        tokens.
        """
        if self._token_callback and self._access_token and self._refresh_token:
            token_data = {
                "access_token": self._access_token,
                "refresh_token": self._refresh_token,
                "expires_at": self._token_expires_at,
            }
            try:
                await self._token_callback(token_data)
            except Exception:
                _LOGGER.exception("Error in token_callback")

    def _is_token_expired(self) -> bool:
        """Check if the current access token is expired or nearing expiration.

        Considers the token expired if the expiration timestamp is not set or
        if the current time is within 60 seconds of the expiration time.

        Returns:
            bool: True if the token is expired or nearing expiration, False otherwise.

        """
        if not self._token_expires_at:
            return True
        return time.time() >= (self._token_expires_at - 60)

    async def get_access_token(self, *, rejected_token: str | None = None) -> str:
        """Return a valid access token, automatically authenticating or refreshing.

        This method checks if the current token is valid. If it's expired or
        nearing expiration, it attempts to refresh it using the refresh token.
        If refreshing fails or no refresh token is available, it performs a full
        authentication using the username and password.

        Callers that arrive while the token is being renewed wait for that
        renewal and share its result: a refresh token may be good for one use.

        Args:
            rejected_token: A token the cloud has just refused although it had
                not expired. If it is still the current one, it is renewed;
                if somebody else renewed it meanwhile, the new one is returned.

        Returns:
            str: A valid access token.

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If the token cannot be obtained for any other reason.

        """
        if (token := self._usable_token(rejected_token)) is not None:
            return token

        async with self._token_lock:
            if (token := self._usable_token(rejected_token)) is not None:
                return token
            token = await self._renew()
        await self._notify_token_change()
        return token

    async def _renew(self) -> str:
        """Refresh the tokens, or else log in again (caller holds the token lock)."""
        if self._refresh_token:
            try:
                return await self._refresh_access_token()
            except PyBticinoException as err:
                _LOGGER.warning("Token refresh failed (%s), attempting full authentication.", err)
        return await self._login()

    def _usable_token(self, rejected_token: str | None) -> str | None:
        """Return the current token, unless it expired or is the refused one."""
        if self._access_token == rejected_token or self._is_token_expired():
            return None
        return self._access_token

    async def authenticate(self) -> None:
        """Perform the initial authentication using username and password.

        This method makes a POST request to the token endpoint with the
        'password' grant type to obtain the initial access and refresh tokens.
        It stores the tokens and their expiration time internally.

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If the login fails for any other reason. The status code
                is the server's, 408 for a timeout, 0 when there was no usable
                response.

        """
        async with self._token_lock:
            await self._login()
        await self._notify_token_change()

    async def _login(self) -> str:
        """Log in with the username and password (caller holds the token lock)."""
        try:
            token = await self._request_tokens(
                {
                    "grant_type": "password",
                    "username": self._username,
                    "password": self._password,
                    "scope": self._scope,
                    "app_version": self._app_version,
                }
            )
        except ApiError as err:
            if err.status_code == 400 and err.error_message == "invalid_grant":
                err_msg = "Authentication failed: Invalid credentials or grant"
                raise AuthError(err_msg) from err
            raise
        _LOGGER.info("Authentication successful. Access token obtained.")
        return token

    async def _refresh_access_token(self) -> str:
        """Renew the tokens with the refresh token (caller holds the token lock).

        A refresh token the cloud rejects is forgotten. Any other failure keeps
        it, since it may still work once the cloud is back.
        """
        _LOGGER.info("Refreshing access token...")
        try:
            token = await self._request_tokens({"grant_type": "refresh_token", "refresh_token": self._refresh_token})
        except ApiError as err:
            if err.status_code in (400, 401):
                self._access_token = None
                self._refresh_token = None
                self._token_expires_at = None
            raise
        _LOGGER.info("Access token refreshed successfully.")
        return token

    async def _request_tokens(self, grant: dict[str, Any]) -> str:
        """Request tokens with the given grant, store them, return the access token."""
        session = await self._get_session()
        try:
            async with session.post(
                BASE_URL + TOKEN_ENDPOINT,
                data={**grant, "client_id": self._client_id, "client_secret": self._client_secret},
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status >= 400:
                    raise await api_error_from(response)
                token_data = await response.json()
        except TimeoutError as err:
            raise ApiError(408, "Token request timed out") from err
        except (aiohttp.ClientError, ValueError) as err:
            raise ApiError(0, f"Token request failed: {err}") from err
        if not isinstance(token_data, dict):
            raise ApiError(0, f"Unexpected token response: {type(token_data).__name__}")

        _LOGGER.debug(
            "Token response received (expires_in=%s, token_type=%s)",
            token_data.get("expires_in"),
            token_data.get("token_type"),
        )
        access_token = token_data.get("access_token")
        refresh_token = token_data.get("refresh_token", self._refresh_token)
        if not access_token or not refresh_token:
            raise ApiError(0, "Missing tokens in the token response")

        expires_in = token_data.get("expires_in")
        if not expires_in:
            _LOGGER.warning("No 'expires_in' found in token response.")
        self._access_token = access_token
        self._refresh_token = refresh_token
        # A shorter life would count as over at once, and renew the token without end.
        self._token_expires_at = time.time() + max(int(expires_in or 0), _MIN_TOKEN_LIFETIME)
        return access_token


async def api_error_from(response: aiohttp.ClientResponse) -> ApiError:
    """Return the `ApiError` for an HTTP error response, with the cloud's message."""
    text = await response.text(errors="replace")
    try:
        error = json.loads(text).get("error")
    except (ValueError, AttributeError):
        error = None  # not JSON, or not an object
    if isinstance(error, dict):
        error = error.get("message")
    return ApiError(response.status, str(error or text))
