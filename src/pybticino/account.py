"""Represents a pybticino account."""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import aiohttp

# Import AuthHandler for runtime checks like isinstance
from ._log import without_link_keys
from .auth import AuthHandler, api_error_from
from .const import (
    ADD_PUSH_CONTEXT_ENDPOINT,
    BASE_URL,
    DEFAULT_ANDROID_VERSION,
    DEFAULT_APP_VERSION,
    DEFAULT_BUILD_NUMBER,
    DEFAULT_DEVICE_INFO,
    DROP_PUSH_CONTEXT_ENDPOINT,
    GETCONFIGS_ENDPOINT,
    GETEVENTS_ENDPOINT,
    HOMESDATA_ENDPOINT,
    HOMESTATUS_ENDPOINT,
    SETCONFIGS_ENDPOINT,
    SETSTATE_ENDPOINT,
    TURN_BASE_URL,
    TURN_ENDPOINT,
    build_user_agent,
)
from .exceptions import ApiError
from .models import Home, Module  # Import basic models

LOG = logging.getLogger(__name__)


class AsyncAccount:
    """Represents a BTicino user account and provides methods to interact with the API.

    This class is the main entry point for interacting with the user's homes and
    modules after successful authentication. It uses an `AuthHandler` instance
    to manage authentication tokens and an `aiohttp.ClientSession` (obtained
    from the `AuthHandler`) to make API requests.

    Attributes:
        auth_handler (AuthHandler): The authentication handler instance used for
                                    managing tokens and the HTTP session.
        user (Optional[str]): The email address of the authenticated user, populated
                              after calling `async_update_topology`.
        homes (dict[str, Home]): A dictionary mapping home IDs to `Home` objects,
                                 populated after calling `async_update_topology`.
        raw_data (dict[str, Any]): The last raw response received from the
                                   `/homesdata` endpoint.

    """

    def __init__(
        self,
        auth_handler: AuthHandler,
        app_version: str = DEFAULT_APP_VERSION,
        build_number: str = DEFAULT_BUILD_NUMBER,
        android_version: str = DEFAULT_ANDROID_VERSION,
        device_info: str = DEFAULT_DEVICE_INFO,
    ) -> None:
        """Initialize the AsyncAccount.

        Args:
            auth_handler (AuthHandler): An initialized and authenticated
                                        `AuthHandler` instance.
            app_version (str): The application version string to use in User-Agent.
                               Defaults to `DEFAULT_APP_VERSION`.
            build_number (str): The build number string to use in User-Agent.
                                Defaults to `DEFAULT_BUILD_NUMBER`.
            android_version (str): The Android version string to use in User-Agent.
                                   Defaults to `DEFAULT_ANDROID_VERSION`.
            device_info (str): The device info string to use in User-Agent.
                               Defaults to `DEFAULT_DEVICE_INFO`.

        Raises:
            TypeError: If `auth_handler` is not an instance of `AuthHandler`.

        """
        # Runtime check needs AuthHandler to be defined
        if not isinstance(auth_handler, AuthHandler):
            err_msg = "auth_handler must be an instance of AuthHandler"
            raise TypeError(err_msg)
        self.auth_handler: AuthHandler = auth_handler
        self.user: str | None = None  # Store user email if available
        self.homes: dict[str, Home] = {}  # Store Home objects keyed by home_id
        self.raw_data: dict[str, Any] = {}  # Store last raw homesdata response

        # Store User-Agent components
        self._app_version = app_version
        self._build_number = build_number
        self._android_version = android_version
        self._device_info = device_info

    async def _async_post_api_request(
        self,
        endpoint: str,
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
        timeout: int = 30,
        base_url: str = BASE_URL,
    ) -> dict[str, Any]:
        """Make an authenticated POST request, renewing the token once if it is refused.

        The cloud can refuse a token that has not expired yet. The request had
        no effect then, so it is safe to send it again.

        Args:
            endpoint (str): The API endpoint path (e.g., '/api/homesdata').
            params (Optional[dict[str, Any]]): URL parameters for the request.
            json_data (Optional[dict[str, Any]]): JSON payload for the request body.
            timeout (int): Request timeout in seconds. Defaults to 30.
            base_url (str): The host to call. Defaults to the main API.

        Returns:
            dict[str, Any]: The JSON response body as a dictionary. Returns an
                            empty dictionary for 204 No Content responses.

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If the API returns an error status code (>= 400), with
                      that code; 408 if the request times out; 0 if it gets no
                      usable response.

        """
        access_token = await self.auth_handler.get_access_token()
        try:
            return await self._async_post(access_token, endpoint, params, json_data, timeout, base_url)
        except ApiError as err:
            if not err.token_rejected:
                raise
        access_token = await self.auth_handler.get_access_token(rejected_token=access_token)
        return await self._async_post(access_token, endpoint, params, json_data, timeout, base_url)

    async def _async_post(
        self,
        access_token: str,
        endpoint: str,
        params: dict[str, Any] | None,
        json_data: dict[str, Any] | None,
        timeout: int,
        base_url: str,
    ) -> dict[str, Any]:
        """Make one POST request with the given token."""
        url = base_url + endpoint
        user_agent = build_user_agent(
            app_version=self._app_version,
            build_number=self._build_number,
            android_version=self._android_version,
            device_info=self._device_info,
        )
        headers = {
            "Authorization": f"Bearer {access_token}",
            "User-Agent": user_agent,
            "Content-Type": "application/json; charset=utf-8",  # Assume JSON for POST
        }

        session = await self.auth_handler._get_session()  # type: ignore[protected-access]

        LOG.debug("Making ASYNC POST request to %s", url)
        LOG.debug(
            "Headers: %s",
            {k: ("<redacted>" if k.lower() == "authorization" else v) for k, v in headers.items()},
        )
        LOG.debug("Params: %s", params)
        LOG.debug("JSON Data: %s", {k: "<redacted>" if k == "credentials" else v for k, v in (json_data or {}).items()})

        try:
            async with session.post(
                url,
                headers=headers,
                params=params,
                json=json_data,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                LOG.debug("Response status code: %s", response.status)
                LOG.debug("Response headers: %s", response.headers)

                if response.status >= 400:
                    error = await api_error_from(response)
                    LOG.debug("POST %s failed: %s", url, error)
                    raise error

                # Handle empty response body for certain status codes if necessary
                if response.status == 204:  # No Content
                    return {}  # Return empty dict for consistency

                answer = await response.json()

        except TimeoutError as err:
            LOG.debug("Request timed out: POST %s", url)
            raise ApiError(408, "Request timed out") from err
        except (aiohttp.ClientError, ValueError) as err:
            LOG.debug("Request error: POST %s: %s", url, err)
            raise ApiError(0, f"Request error: {err}") from err

        if answer is None:  # an empty body, or null
            return {}
        if not isinstance(answer, dict):
            raise ApiError(0, f"Unexpected answer: {answer!r}")
        return answer

    async def async_update_topology(
        self,
        device_types: list[str] | None = None,
    ) -> None:
        """Fetch the user's home topology (homes and modules) from the API.

        This method calls the `/api/homesdata` endpoint to retrieve information
        about the user's homes and the modules within them. It populates the
        `self.homes` dictionary with `Home` objects and `self.user` with the
        user's email address. It also stores the raw response in `self.raw_data`.

        Args:
            device_types (Optional[list[str]]): A list of device type strings to
                filter the results. When omitted, no filter is sent and the API
                returns all module types for the user's homes — this matches the
                natural API behaviour and ensures newer BTicino models (e.g. BNC3
                on Classe 300X) are returned without requiring a hardcoded list
                update here.

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If the API call fails.

        """
        payload: dict[str, Any] = {
            "app_type": "app_camera",  # Keep this specific type for pybticino
            "app_version": self._app_version,
            "sync_measurements": False,
        }
        if device_types is not None:
            payload["device_types"] = device_types

        homes_data = await self._async_post_api_request(
            endpoint=HOMESDATA_ENDPOINT,
            json_data=payload,
        )

        # Basic processing similar to pyatmo
        self.raw_data = homes_data  # Store the raw response
        body = self.raw_data.get("body") or {}
        self.user = (body.get("user") or {}).get("email")

        # Clear existing homes before processing new data
        self.homes.clear()

        for home_data in body.get("homes") or []:
            home_id = home_data.get("id")
            if not home_id:
                LOG.warning("Skipping home with missing ID: %s", home_data.get("name"))
                continue

            # Create basic Module objects (can be refined later)
            modules = []
            for module_data in home_data.get("modules") or []:
                mod_id = module_data.get("id")
                if not mod_id:
                    LOG.warning("Skipping module with missing ID in home %s", home_id)
                    continue
                modules.append(
                    Module(
                        id=mod_id,
                        name=module_data.get("name", "Unknown Module"),
                        type=module_data.get("type", "Unknown Type"),
                        bridge=module_data.get("bridge"),
                        raw_data=module_data,
                    ),
                )

            # Create Home object
            self.homes[home_id] = Home(
                id=home_id,
                name=home_data.get("name", "Unknown Home"),
                modules=modules,
                raw_data=home_data,
            )
            LOG.debug("Processed home: %s (%s)", self.homes[home_id].name, home_id)

        LOG.info("Topology updated. Found %d homes.", len(self.homes))

    async def async_get_home_status(
        self,
        home_id: str,
        device_types: list[str] | None = None,
    ) -> dict[str, Any]:
        """Retrieve the current status of modules for a specific home.

        Calls the `/syncapi/v1/homestatus` endpoint and returns its answer. The
        cloud leaves a bridge that is offline out of the modules, and names it
        in `errors`: it is added to the modules here, as not reachable.

        Args:
            home_id (str): The ID of the home for which to retrieve the status.
                           Must exist in `self.homes`.
            device_types (Optional[list[str]]): A list of device type strings to
                filter the results. When omitted, no filter is sent and the API
                returns all module types for the home.

        Returns:
            dict[str, Any]: The raw JSON response from the API containing the
                            home status, or an empty dictionary if the home_id
                            is not found (an error is logged).

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If the API call fails.

        """
        if home_id not in self.homes:
            LOG.error("Home ID %s not found in known homes.", home_id)
            # Or raise a specific error? For now, return empty dict.
            return {}

        payload: dict[str, Any] = {
            "app_type": "app_camera",  # Keep this specific type for pybticino
            "app_version": self._app_version,
            "home_id": home_id,
        }
        if device_types is not None:
            payload["device_types"] = device_types

        # Note: Using the specific HOMESTATUS_ENDPOINT from pybticino's const.py
        status_data = await self._async_post_api_request(
            endpoint=HOMESTATUS_ENDPOINT,
            json_data=payload,
        )
        LOG.debug("Raw status data for home %s: %s", home_id, status_data)
        _add_offline_modules(status_data)
        return status_data

    async def async_set_module_state(
        self,
        home_id: str,
        module_id: str,
        state: dict,
        timezone: str | None = None,  # Keep timezone optionality
        bridge_id: str | None = None,  # Keep bridge_id optionality
    ) -> dict[str, Any]:
        """Set the state of a specific module.

        Calls the `/syncapi/v1/setstate` endpoint to change the state of a module
        (e.g., unlock a door lock, turn on a light).

        Args:
            home_id (str): The ID of the home containing the module.
            module_id (str): The ID of the module to control.
            state (dict): A dictionary representing the desired state change.
                          The keys and values depend on the module type
                          (e.g., `{'lock': False}` for unlocking).
            timezone (Optional[str]): The timezone string (e.g., 'Europe/Rome').
                                      Recommended to include based on API logs.
            bridge_id (Optional[str]): The ID of the bridge module, if the target
                                       module is connected via a bridge.

        Returns:
            dict[str, Any]: The raw JSON response from the API, typically
                            indicating the status of the operation.

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If the API call fails, or if the cloud accepts the
                request and refuses the command (status code 200).

        """
        # Construct the module payload part (same logic as original)
        module_payload = {"id": module_id}
        module_payload.update(state)

        if bridge_id and module_id != bridge_id:
            module_payload["bridge"] = bridge_id
            LOG.debug(
                "Adding bridge ID %s to payload for module %s",
                bridge_id,
                module_id,
            )
        elif bridge_id and module_id == bridge_id:
            LOG.debug(
                "Target module %s is the bridge, not adding bridge ID to payload.",
                module_id,
            )
        elif not bridge_id and "-" in module_id and ":" not in module_id:
            LOG.warning(
                "Setting state for potentially bridged module %s without explicit bridge ID. Call might fail.",
                module_id,
            )

        home_payload = {"id": home_id, "modules": [module_payload]}

        if timezone:
            home_payload["timezone"] = timezone
            LOG.debug("Adding timezone %s to home payload", timezone)
        else:
            # Keep the warning from original code
            LOG.warning(
                "Calling setstate without timezone. Call might fail based on logs.",
            )

        payload = {
            "app_type": "app_camera",  # Keep this specific type for pybticino
            "app_version": self._app_version,
            "home": home_payload,
        }

        # Note: Using the specific SETSTATE_ENDPOINT from pybticino's const.py
        result = await self._async_post_api_request(
            endpoint=SETSTATE_ENDPOINT,
            json_data=payload,
        )
        LOG.debug("Set state result: %s", result)
        _raise_if_refused(result)
        return result

    async def async_open_entrance(self, home_id: str, bridge_id: str, timezone: str | None = None) -> None:
        """Open the door of the external unit that rings, is in a call or shows its video.

        The key on the app's live video does this. The command names the bridge,
        and the bridge passes it on to the unit it has a session with, also one
        that is not among the home's modules. Without a session the cloud
        accepts the command all the same, and no door opens. A door lock with a
        module of its own (``BNDL``) opens at any time, with
        `async_set_module_state`.

        Args:
            home_id: The ID of the home.
            bridge_id: The ID of the bridge.
            timezone: The timezone of the home (e.g., 'Europe/Rome').

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If the API call fails or the cloud refuses the command.

        """
        await self.async_set_module_state(home_id, bridge_id, {"lock": False}, timezone)

    async def async_get_module_configs(
        self,
        home_id: str,
        module_ids: list[str],
    ) -> dict[str, Any]:
        """Retrieve configuration for one or more modules.

        Calls the `/syncapi/v1/getconfigs` endpoint. This endpoint returns
        module configuration data that is not included in `/homestatus` or
        `/homesdata`, for example do-not-disturb settings on BNC3 modules.

        Args:
            home_id: The ID of the home containing the modules.
            module_ids: List of module IDs for which configuration should be read.

        Returns:
            Raw JSON response from the API.

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If the API call fails.
        """
        payload = {
            "module_ids": module_ids,
            "home_id": home_id,
            "app_identifier": "app_camera",
        }

        result = await self._async_post_api_request(
            endpoint=GETCONFIGS_ENDPOINT,
            json_data=payload,
        )
        LOG.debug("Module configs result for home %s: %s", home_id, result)
        return result

    async def async_set_module_configs(
        self,
        home_id: str,
        module_id: str,
        module_type: str,
        configs: dict[str, Any],
    ) -> dict[str, Any]:
        """Set configuration for a module.

        Calls the `/syncapi/v1/setconfigs` endpoint. This endpoint is used for
        module configuration data, such as do-not-disturb settings, rather than
        regular state changes handled by `/setstate`.

        Args:
            home_id: The ID of the home containing the module.
            module_id: The ID of the module to configure.
            module_type: The BTicino module type, for example `BNC3`.
            configs: Configuration keys to set on the module.

        Returns:
            Raw JSON response from the API.

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If the API call fails.
        """
        module_payload = {
            "id": module_id,
            "type": module_type,
            "last_configs_update": int(time.time() * 1000),
        }
        module_payload.update(configs)

        payload = {
            "app_identifier": "app_camera",
            "home": {
                "id": home_id,
                "modules": [module_payload],
            },
        }

        result = await self._async_post_api_request(
            endpoint=SETCONFIGS_ENDPOINT,
            json_data=payload,
        )
        LOG.debug("Set module configs result: %s", result)
        _raise_if_refused(result)
        return result

    async def async_get_do_not_disturb_config(
        self,
        home_id: str,
        module_id: str,
    ) -> dict[str, Any] | None:
        """Retrieve the do-not-disturb configuration for a module.

        Args:
            home_id: The ID of the home containing the module.
            module_id: The ID of the module to read.

        Returns:
            The `do_not_disturb` configuration dictionary, or `None` if it is
            not present in the response.
        """
        result = await self.async_get_module_configs(
            home_id=home_id,
            module_ids=[module_id],
        )

        modules = result.get("body", {}).get("home", {}).get("modules", [])

        for module in modules:
            if module.get("id") == module_id:
                dnd_config = module.get("do_not_disturb")
                if isinstance(dnd_config, dict):
                    return dnd_config
                return None

        return None

    async def async_set_do_not_disturb_config(
        self,
        home_id: str,
        module_id: str,
        dnd_config: dict[str, Any],
        module_type: str = "BNC3",
    ) -> dict[str, Any]:
        """Set the do-not-disturb configuration for a module.

        Args:
            home_id: The ID of the home containing the module.
            module_id: The ID of the module to configure.
            dnd_config: The do-not-disturb config to write.
            module_type: The BTicino module type. Defaults to `BNC3`.

        Returns:
            Raw JSON response from the API.
        """
        return await self.async_set_module_configs(
            home_id=home_id,
            module_id=module_id,
            module_type=module_type,
            configs={
                "do_not_disturb": dnd_config,
            },
        )

    async def async_get_professional_studio_config(
        self,
        home_id: str,
        module_id: str,
    ) -> dict[str, Any] | None:
        """Retrieve the professional-studio configuration for a module."""
        result = await self.async_get_module_configs(
            home_id=home_id,
            module_ids=[module_id],
        )

        modules = result.get("body", {}).get("home", {}).get("modules", [])

        for module in modules:
            if module.get("id") == module_id:
                professional_studio_config = module.get("professional_studio")
                if isinstance(professional_studio_config, dict):
                    return professional_studio_config
                return None

        return None

    async def async_set_professional_studio_config(
        self,
        home_id: str,
        module_id: str,
        professional_studio_config: dict[str, Any],
        module_type: str = "BNC3",
    ) -> dict[str, Any]:
        """Set the professional-studio configuration for a module."""
        return await self.async_set_module_configs(
            home_id=home_id,
            module_id=module_id,
            module_type=module_type,
            configs={
                "professional_studio": professional_studio_config,
            },
        )

    async def async_get_events(self, home_id: str, size: int = 30) -> dict[str, Any]:
        """Retrieve the event history for a specific home.

        Calls the `/api/getevents` endpoint to fetch recent events for the home.
        Note that this method currently returns the raw API response dictionary.
        Further processing into `Event` objects might be added later.

        Args:
            home_id (str): The ID of the home for which to retrieve events.
                           Must exist in `self.homes`.
            size (int): The maximum number of events to retrieve. Defaults to 30.

        Returns:
            dict[str, Any]: The raw JSON response from the API containing the
                            events, or an empty dictionary if the home_id is not
                            found (an error is logged).

        Raises:
            AuthError: If the cloud rejects the username and password.
            ApiError: If the API call fails.

        """
        if home_id not in self.homes:
            LOG.error("Home ID %s not found for getting events.", home_id)
            return {}  # Return empty dict or raise?

        payload = {
            "app_type": "app_camera",  # Keep this specific type for pybticino
            "app_version": self._app_version,
            "home_id": home_id,
            "size": size,
        }

        # Note: Using the specific GETEVENTS_ENDPOINT from pybticino's const.py
        events_data = await self._async_post_api_request(
            endpoint=GETEVENTS_ENDPOINT,
            json_data=payload,
        )

        # For now, just return the raw data
        LOG.debug("Raw events data for home %s: %s", home_id, without_link_keys(events_data))
        return events_data

    async def async_get_turn_servers(self) -> list[dict[str, Any]]:
        """Fetch TURN/STUN server credentials for WebRTC.

        Makes a POST request to the TURN endpoint using the same headers
        and format as all other API calls (User-Agent, JSON content type).

        Returns:
            A list of ICE server dicts, each containing:
            - urls: list of TURN/STUN URLs
            - username: TURN username
            - credential: TURN password
            - credentialType: usually "password"

        Raises:
            AuthError: If authentication fails.
            ApiError: If the API request fails.

        """
        result = await self._async_post_api_request(
            endpoint=TURN_ENDPOINT,
            json_data={"client_type": "user"},
            timeout=15,
            base_url=TURN_BASE_URL,
        )
        ice_servers = result.get("body", result).get("iceServers", [])
        LOG.debug("Got %d ICE servers", len(ice_servers))
        return ice_servers

    async def async_add_push_context(self, device_token: str, device_name: str) -> None:
        """Have the cloud send the account's pushes to one more Android phone.

        Args:
            device_token: The FCM token of the phone (see `FcmClient`).
            device_name: What the cloud calls it.

        Raises:
            AuthError: If authentication fails.
            ApiError: If the API request fails.

        """
        context = {
            **self._push_context(device_token),
            "device_version": device_name,
            "os_version": self._android_version,
        }
        await self._async_post_api_request(ADD_PUSH_CONTEXT_ENDPOINT, json_data=context)

    async def async_drop_push_context(self, device_token: str) -> None:
        """Have the cloud stop sending pushes to a phone.

        Raises:
            AuthError: If authentication fails.
            ApiError: If the API request fails.

        """
        await self._async_post_api_request(DROP_PUSH_CONTEXT_ENDPOINT, json_data=self._push_context(device_token))

    def _push_context(self, device_token: str) -> dict[str, Any]:
        return {
            "credentials": json.dumps({"device_token": device_token}),
            "type": "Android",
            "app_version": self._build_number,
            "app_type": "app_camera",
        }


_MODULE_OFFLINE = 2


def _add_offline_modules(status_data: dict[str, Any]) -> None:
    """Add the modules that are offline to the home's status, as not reachable.

    For an offline bridge the cloud answers ``{"home": {"id": ...}, "errors":
    [{"code": 2, "id": <bridge>}]}``, with no modules (bticino_intercom#72).
    What its other codes mean is not known, so they are left alone.
    """
    body = status_data.get("body") or {}
    errors = body.get("errors")
    offline = [
        {"id": error["id"], "reachable": False}
        for error in (errors if isinstance(errors, list) else [])
        if isinstance(error, dict) and error.get("code") == _MODULE_OFFLINE and error.get("id")
    ]
    if offline and (home := body.get("home")):
        home["modules"] = [*(home.get("modules") or []), *offline]


def _raise_if_refused(result: dict[str, Any]) -> None:
    """Raise when a command's 200 response says that the command was refused.

    The cloud answers ``{"status": "ok", "errors": [{"code": 5, "command":
    "lock", "id": ...}]}`` to a command the module does not take
    (bticino_intercom#57): the request went through, the door stayed shut.
    """
    errors = result.get("errors") or (result.get("body") or {}).get("errors")
    if errors or result.get("status", "ok") != "ok":
        raise ApiError(200, f"Command refused: {errors or result}")
