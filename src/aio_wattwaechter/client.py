"""Async client for the WattWächter smart meter API."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any, TypeVar

import aiohttp

from .exceptions import (
    WattwaechterAuthenticationError,
    WattwaechterBadRequestError,
    WattwaechterConnectionError,
    WattwaechterNotFoundError,
    WattwaechterPayloadTooLargeError,
    WattwaechterRateLimitError,
)
from .models import (
    AliveResponse,
    CaCertActionResponse,
    CaCertStatus,
    HighResHistory,
    LedInfo,
    LowResHistory,
    MeterData,
    ModbusStatus,
    MqttStatus,
    OtaCheckResponse,
    SelfTestResult,
    Settings,
    SystemInfo,
    TimezoneEntry,
    TokenGenerateResponse,
    WifiScanResponse,
    _parse_alive,
    _parse_ca_cert_action,
    _parse_ca_cert_status,
    _parse_high_res_history,
    _parse_led_info,
    _parse_low_res_history,
    _parse_meter_data,
    _parse_modbus_status,
    _parse_mqtt_status,
    _parse_ota_check,
    _parse_self_test,
    _parse_settings,
    _parse_system_info,
    _parse_timezones,
    _parse_token_generate,
    _parse_wifi_scan,
)

_LOGGER = logging.getLogger(__name__)

# Upper limit for a whole request including a long body (logs, history). A device
# that stops sending is detected earlier, after the request timeout.
BODY_TIMEOUT = 300
DEFAULT_TIMEOUT = 10
OTA_START_TIMEOUT = 30


class Wattwaechter:
    """Async client for the WattWächter smart meter API.

    Authentication is disabled by default on the device. Pass a token
    only if authentication has been enabled.

    Args:
        host: Hostname or IP address of the device.
        token: Optional API token (READ or WRITE) for authentication.
        session: Optional aiohttp.ClientSession to reuse.
        request_timeout: Request timeout in seconds.

    Example:
        async with Wattwaechter("192.168.1.100") as client:
            data = await client.meter_data()
            print(f"Power: {data.power} W")
    """

    def __init__(
        self,
        host: str,
        *,
        token: str | None = None,
        session: aiohttp.ClientSession | None = None,
        request_timeout: int = DEFAULT_TIMEOUT,
        max_retries: int = 3,
    ) -> None:
        """Initialize the WattWächter client."""
        self._host = host
        self._token = token
        self._session = session
        self._close_session = False
        self._request_timeout = request_timeout
        self._max_retries = max(1, max_retries)
        self._base_url = f"http://{host}/api/v1"

    @property
    def host(self) -> str:
        """Return the device host."""
        return self._host

    async def _ensure_session(self) -> aiohttp.ClientSession:
        """Ensure an aiohttp session exists."""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
            self._close_session = True
        return self._session

    def _headers(self, require_auth: bool = True) -> dict[str, str]:
        """Build request headers."""
        headers: dict[str, str] = {}
        if self._token and require_auth:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    async def _do_request(
        self,
        method: str,
        path: str,
        *,
        require_auth: bool = True,
        json_data: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> aiohttp.ClientResponse:
        """Execute an HTTP request with automatic retry on 429/503.

        Returns the raw aiohttp response for further processing.
        """
        session = await self._ensure_session()
        url = f"{self._base_url}{path}"
        last_err: Exception | None = None

        for attempt in range(self._max_retries):
            try:
                async with asyncio.timeout(timeout or self._request_timeout):
                    resp = await session.request(
                        method,
                        url,
                        timeout=aiohttp.ClientTimeout(
                            total=BODY_TIMEOUT,
                            sock_read=timeout or self._request_timeout,
                        ),
                        headers=self._headers(require_auth),
                        json=json_data,
                        params=params,
                    )
            except (TimeoutError, aiohttp.ClientError) as err:
                raise WattwaechterConnectionError(
                    f"Cannot connect to {self._host}: {err}"
                ) from err

            if resp.status not in (429, 503):
                await self._read_body(resp)
                return resp

            # Retry on rate limit or device busy
            retry_after = resp.headers.get("Retry-After")
            wait = _parse_retry_after(retry_after, attempt + 1)
            last_err = WattwaechterRateLimitError(
                "Rate limit exceeded", retry_after=wait
            ) if resp.status == 429 else WattwaechterConnectionError(
                f"Device busy (503), retry after {wait}s"
            )
            resp.release()
            if attempt + 1 == self._max_retries:
                break
            _LOGGER.debug(
                "Request to %s returned %s, retrying in %ss (attempt %d/%d)",
                path, resp.status, wait, attempt + 1, self._max_retries,
            )
            await asyncio.sleep(wait)

        assert last_err is not None
        raise last_err

    async def _read_body(self, resp: aiohttp.ClientResponse) -> None:
        """Read the whole body; aiohttp keeps it for json(), text() and read().

        The connection can still break or stall after the headers.
        """
        try:
            await resp.read()
        except (TimeoutError, aiohttp.ClientError) as err:
            raise WattwaechterConnectionError(
                f"Connection to {self._host} lost while reading the response: {err}"
            ) from err

    def _handle_error_status(self, resp: aiohttp.ClientResponse, path: str) -> None:
        """Raise appropriate exceptions for HTTP error status codes."""
        if resp.status == 400:
            raise WattwaechterBadRequestError(
                f"Bad request to {path}"
            )

        if resp.status == 401:
            raise WattwaechterAuthenticationError("Invalid or missing API token")

        if resp.status == 403:
            raise WattwaechterAuthenticationError(
                "Forbidden — insufficient permissions"
            )

        if resp.status == 404:
            raise WattwaechterNotFoundError(
                f"Resource not found: {path}"
            )

        if resp.status == 413:
            raise WattwaechterPayloadTooLargeError(
                "Request payload too large"
            )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        require_auth: bool = True,
        json_data: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Make an API request and return the JSON response.

        Raises:
            WattwaechterConnectionError: On connection/timeout/unexpected errors.
            WattwaechterAuthenticationError: On 401/403 responses.
            WattwaechterBadRequestError: On 400 responses.
            WattwaechterNotFoundError: On 404 responses.
            WattwaechterPayloadTooLargeError: On 413 responses.
            WattwaechterRateLimitError: On 429 responses.
        """
        resp = await self._do_request(
            method, path, require_auth=require_auth,
            json_data=json_data, params=params, timeout=timeout,
        )

        if resp.status == 204:
            return {}

        self._handle_error_status(resp, path)

        if resp.status not in (200, 202):
            raise WattwaechterConnectionError(
                f"Unexpected status {resp.status} from {path}"
            )

        try:
            data: dict[str, Any] = await resp.json()
        except (aiohttp.ContentTypeError, ValueError) as err:
            raise WattwaechterConnectionError(
                f"Invalid JSON response from {path}: {err}"
            ) from err
        if not isinstance(data, dict):
            raise WattwaechterConnectionError(
                f"Invalid JSON response from {path}: not an object"
            )
        return data

    async def _request_text(
        self,
        method: str,
        path: str,
        *,
        require_auth: bool = True,
        params: dict[str, str] | None = None,
    ) -> str | None:
        """Make an API request and return the text response.

        Returns None if no content is available (HTTP 204).
        """
        resp = await self._do_request(
            method, path, require_auth=require_auth, params=params,
        )

        if resp.status == 204:
            return None

        self._handle_error_status(resp, path)

        if resp.status not in (200, 202):
            raise WattwaechterConnectionError(
                f"Unexpected status {resp.status} from {path}"
            )

        # Log lines are cut bytewise on the device, which can split a
        # multibyte character.
        return await resp.text(errors="replace")

    # --- System endpoints ---

    async def alive(self) -> AliveResponse:
        """Check device connectivity (no auth required).

        GET /api/v1/system/alive
        """
        data = await self._request("GET", "/system/alive", require_auth=False)
        return _convert(_parse_alive, data)

    async def system_info(self) -> SystemInfo:
        """Get system diagnostic information.

        GET /api/v1/system/info
        """
        data = await self._request("GET", "/system/info")
        return _convert(_parse_system_info, data)

    async def led(self) -> LedInfo:
        """Get current LED status.

        GET /api/v1/system/led
        """
        data = await self._request("GET", "/system/led")
        return _convert(_parse_led_info, data)

    async def selftest(self) -> SelfTestResult:
        """Run IR transceiver self-test (~2 seconds).

        POST /api/v1/system/selftest
        Not available on gas/water devices (WattwaechterNotFoundError).
        """
        data = await self._request("POST", "/system/selftest")
        return _convert(_parse_self_test, data)

    async def wifi_scan(self, *, refresh: bool = False) -> WifiScanResponse:
        """Scan for available WiFi networks.

        GET /api/v1/system/wifi_scan
        """
        params = {"refresh": "true"} if refresh else None
        data = await self._request(
            "GET", "/system/wifi_scan", require_auth=False, params=params
        )
        return _convert(_parse_wifi_scan, data)

    async def timezones(self) -> list[TimezoneEntry]:
        """Get all supported timezones.

        GET /api/v1/system/timezones
        Returns list of TimezoneEntry with name and utc_offset_min.
        """
        resp = await self._do_request("GET", "/system/timezones")
        self._handle_error_status(resp, "/system/timezones")
        if resp.status != 200:
            raise WattwaechterConnectionError(
                f"Unexpected status {resp.status} from /system/timezones"
            )
        try:
            data = await resp.json()
        except (aiohttp.ContentTypeError, ValueError) as err:
            raise WattwaechterConnectionError(
                f"Invalid JSON response from /system/timezones: {err}"
            ) from err
        return _convert(_parse_timezones, data)

    async def reboot(self) -> bool:
        """Reboot the device (requires WRITE token).

        POST /api/v1/system/reboot
        """
        data = await self._request("POST", "/system/reboot")
        return bool(data.get("rebooting", False))

    # --- History / Meter endpoints ---

    async def meter_data(self) -> MeterData | None:
        """Get the latest smart meter reading.

        GET /api/v1/history/latest
        Returns None if no data is available yet (HTTP 204).
        """
        data = await self._request("GET", "/history/latest")
        if not data:
            return None
        return _convert(_parse_meter_data, data)

    async def history_high_res(self, date: str) -> HighResHistory:
        """Get 15-minute resolution history for a specific date.

        GET /api/v1/history/highRes?date=YYYY-MM-DD

        Args:
            date: Date in YYYY-MM-DD format.
        """
        data = await self._request(
            "GET", "/history/highRes", params={"date": date}
        )
        if not data:
            return HighResHistory(
                start=date,
                days=1,
                items=[],
                import_total_kwh=0.0,
                export_total_kwh=0.0,
            )
        return _convert(_parse_high_res_history, data)

    async def history_low_res(self, start: str, days: int) -> LowResHistory:
        """Get daily resolution history over a date range.

        GET /api/v1/history/lowRes?start=YYYY-MM-DD&days=N

        Args:
            start: Start date in YYYY-MM-DD format.
            days: Number of days (1-31).
        """
        data = await self._request(
            "GET", "/history/lowRes",
            params={"start": start, "days": str(days)},
        )
        if not data:
            # HTTP 204: no daily record in the range.
            return LowResHistory(
                start=start, items=[], import_total_kwh=0.0, export_total_kwh=0.0
            )
        return _convert(_parse_low_res_history, data)

    # --- Log endpoints ---

    async def logs_rawdump(self) -> bytes | None:
        """Get raw smart meter buffer dump (binary SML data).

        GET /api/v1/logs/rawdump
        Returns None if no data is available (HTTP 204).
        Not available on gas/water devices (WattwaechterNotFoundError).
        """
        resp = await self._do_request("GET", "/logs/rawdump")
        if resp.status == 204:
            return None
        self._handle_error_status(resp, "/logs/rawdump")
        if resp.status not in (200, 202):
            raise WattwaechterConnectionError(
                f"Unexpected status {resp.status} from /logs/rawdump"
            )
        return await resp.read()

    async def logs_persistent(self) -> str:
        """Get persistent CSV log file from device storage.

        GET /api/v1/logs/persistent
        """
        result = await self._request_text("GET", "/logs/persistent")
        return result or ""

    async def logs_ram(self) -> str:
        """Get current RAM log snapshot.

        GET /api/v1/logs/ram
        """
        result = await self._request_text("GET", "/logs/ram")
        return result or ""

    # --- OTA endpoints ---

    async def ota_check(self) -> OtaCheckResponse:
        """Return the result of the device's last firmware update check.

        GET /api/v1/ota/check
        The device checks for updates on its own; this reads the cached result.
        """
        data = await self._request("GET", "/ota/check")
        return _convert(_parse_ota_check, data)

    async def ota_start(self) -> bool:
        """Start the OTA firmware update (requires WRITE token).

        POST /api/v1/ota/start
        Returns True if the device starts the update: it then downloads,
        installs and reboots. Returns False if no update is available.
        """
        # The device asks the update server before it answers.
        data = await self._request(
            "POST", "/ota/start", timeout=max(self._request_timeout, OTA_START_TIMEOUT)
        )
        return bool(data.get("ok", False) and data.get("update_available", True))

    # --- Settings endpoints ---

    async def settings(self) -> Settings:
        """Get all device settings.

        GET /api/v1/settings
        Note: Passwords are excluded from the response.
        """
        data = await self._request("GET", "/settings")
        return _convert(_parse_settings, data)

    async def update_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        """Update device settings (requires WRITE token).

        POST /api/v1/settings
        Partial update — only send fields you want to change.

        Args:
            settings: Dictionary of settings to update.

        Returns:
            The request as echoed by the device. Values the device ignored
            or adjusted are echoed unchanged; read settings() to see what
            is actually in effect.
        """
        data = await self._request("POST", "/settings", json_data=settings)
        applied: dict[str, Any] = data.get("applied", {})
        return applied

    # --- Auth endpoints ---

    async def generate_tokens(self) -> TokenGenerateResponse:
        """Generate new API tokens (requires WRITE token).

        POST /api/v1/auth/tokens/generate
        Tokens are pending until confirmed within 60 seconds.
        """
        data = await self._request("POST", "/auth/tokens/generate")
        return _convert(_parse_token_generate, data)

    async def confirm_tokens(self, new_write_token: str) -> bool:
        """Confirm and activate pending tokens (requires WRITE token).

        POST /api/v1/auth/tokens/confirm

        Args:
            new_write_token: The new WRITE token received from generate_tokens().
        """
        data = await self._request(
            "POST",
            "/auth/tokens/confirm",
            json_data={"new_write_token": new_write_token},
        )
        return bool(data.get("success", False))

    async def setup_token(self) -> dict[str, str]:
        """Get initial setup tokens (only before first WiFi connection).

        GET /api/v1/setup/token
        Returns dict with 'readToken' and 'writeToken'.
        Raises WattwaechterAuthenticationError (403) if initial setup is complete.
        """
        return await self._request(
            "GET", "/setup/token", require_auth=False
        )

    # --- MQTT CA endpoints ---

    async def mqtt_ca_status(self) -> CaCertStatus:
        """Get custom CA certificate status.

        GET /api/v1/mqtt/ca
        """
        data = await self._request("GET", "/mqtt/ca")
        return _convert(_parse_ca_cert_status, data)

    async def mqtt_ca_upload(self, certificate: str) -> CaCertActionResponse:
        """Upload a custom CA certificate for MQTT TLS (requires WRITE token).

        POST /api/v1/mqtt/ca

        Args:
            certificate: PEM-encoded certificate string.
        """
        data = await self._request(
            "POST", "/mqtt/ca", json_data={"certificate": certificate}
        )
        return _convert(_parse_ca_cert_action, data)

    async def mqtt_ca_delete(self) -> CaCertActionResponse:
        """Delete the custom CA certificate (requires WRITE token).

        DELETE /api/v1/mqtt/ca
        Raises WattwaechterNotFoundError if no custom certificate exists.
        """
        data = await self._request("DELETE", "/mqtt/ca")
        return _convert(_parse_ca_cert_action, data)

    # --- MQTT status endpoint ---

    async def mqtt_status(self) -> MqttStatus:
        """Get the current MQTT connection status.

        GET /api/v1/mqtt/status
        Returns broker connection state, last error, and reconnect attempts —
        useful for diagnosing MQTT connection issues.
        """
        data = await self._request("GET", "/mqtt/status")
        return _convert(_parse_mqtt_status, data)

    # --- Modbus TCP endpoint ---

    async def modbus_status(self) -> ModbusStatus:
        """Get the current Modbus TCP server status and register map.

        GET /api/v1/modbus/status
        Returns whether the Modbus server is enabled/running, the port,
        active client connections, and the SunSpec register map with
        current values and OBIS mapping.
        """
        data = await self._request("GET", "/modbus/status")
        return _convert(_parse_modbus_status, data)

    # --- Cloud pairing endpoints ---

    async def cloud_pair(self, pairing_token: str) -> bool:
        """Submit a cloud pairing token (requires WRITE token).

        POST /api/v1/cloud/pair

        Args:
            pairing_token: Pairing token in format WW-XXXXXXXX.
        """
        data = await self._request(
            "POST", "/cloud/pair", json_data={"pairing_token": pairing_token}
        )
        return bool(data.get("success", False))

    async def cloud_unpair(self) -> bool:
        """Remove cloud pairing (requires WRITE token).

        DELETE /api/v1/cloud/pair
        """
        data = await self._request("DELETE", "/cloud/pair")
        return bool(data.get("success", False))

    # --- Context manager ---

    async def __aenter__(self) -> Wattwaechter:
        """Enter async context."""
        return self

    async def __aexit__(self, *args: object) -> None:
        """Exit async context and close session if we own it."""
        await self.close()

    async def close(self) -> None:
        """Close the session if we created it."""
        if self._close_session and self._session and not self._session.closed:
            await self._session.close()


_T = TypeVar("_T")


def _convert(  # noqa: UP047 - type parameters need Python 3.12
    parser: Callable[[Any], _T], data: object
) -> _T:
    """Run a parser; JSON of an unexpected shape raises WattwaechterConnectionError."""
    try:
        return parser(data)
    except (AttributeError, KeyError, TypeError, ValueError) as err:
        raise WattwaechterConnectionError(
            f"Unexpected response from the device: {err!r}"
        ) from err


def _parse_retry_after(value: str | None, default: int) -> int:
    """Parse a Retry-After header in seconds, default if missing or not a number."""
    try:
        return max(0, int(value)) if value else default
    except ValueError:
        return default
