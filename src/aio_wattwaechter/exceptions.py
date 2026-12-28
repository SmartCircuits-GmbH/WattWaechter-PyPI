"""Exceptions for the aio-wattwaechter library."""

from __future__ import annotations


class WattwaechterError(Exception):
    """Base exception for WattWächter API errors."""


class WattwaechterConnectionError(WattwaechterError):
    """Error when the device is unreachable or returns unexpected responses."""


class WattwaechterAuthenticationError(WattwaechterError):
    """Error when authentication fails (invalid or missing token)."""


class WattwaechterRateLimitError(WattwaechterConnectionError):
    """Error when the device rate limit is exceeded.

    A temporary condition like a busy device (503), so callers that handle
    WattwaechterConnectionError cover it as well.
    """

    def __init__(self, message: str, retry_after: int | None = None) -> None:
        """Initialize with optional retry-after hint."""
        super().__init__(message)
        self.retry_after = retry_after


class WattwaechterBadRequestError(WattwaechterError):
    """Error when the request is invalid (HTTP 400)."""


class WattwaechterNotFoundError(WattwaechterError):
    """Error when the requested resource is not found (HTTP 404)."""


class WattwaechterPayloadTooLargeError(WattwaechterError):
    """Error when the request payload exceeds the device limit (HTTP 413)."""


class WattwaechterNoDataError(WattwaechterError):
    """Error when no data is available (HTTP 204)."""
