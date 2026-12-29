"""Tests against a local server for broken and unusual responses."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

import pytest

from aio_wattwaechter import (
    Wattwaechter,
    WattwaechterConnectionError,
    WattwaechterRateLimitError,
)
from aio_wattwaechter.models import LedStatus, MqttState

HEAD = (
    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
    b"Content-Length: %d\r\n\r\n"
)
Reply = Callable[[asyncio.StreamWriter], Awaitable[None]]


@asynccontextmanager
async def _device(reply: Reply) -> AsyncIterator[str]:
    """Serve one scripted reply per connection and yield host:port."""

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            await reply(writer)
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
    finally:
        server.close()


CALLS = [
    lambda c: c.system_info(),
    lambda c: c.timezones(),
    lambda c: c.logs_ram(),
    lambda c: c.logs_rawdump(),
]
CALL_IDS = ["json", "timezones", "text", "bytes"]


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_connection_lost_in_body(
    call: Callable[[Wattwaechter], Awaitable[object]],
) -> None:
    """A connection cut within the body raises WattwaechterConnectionError."""

    async def reply(writer: asyncio.StreamWriter) -> None:
        writer.write(HEAD % 500 + b'{"esp":')
        await writer.drain()

    async with _device(reply) as host, Wattwaechter(host) as client:
        with pytest.raises(WattwaechterConnectionError, match="reading the response"):
            await call(client)


@pytest.mark.parametrize("call", CALLS, ids=CALL_IDS)
async def test_stall_in_body(
    call: Callable[[Wattwaechter], Awaitable[object]],
) -> None:
    """A device that stops sending within the body runs into the request timeout."""
    done = asyncio.Event()

    async def reply(writer: asyncio.StreamWriter) -> None:
        writer.write(HEAD % 500 + b'{"esp":')
        await writer.drain()
        await done.wait()

    async with (
        _device(reply) as host,
        Wattwaechter(host, request_timeout=1) as client,
    ):
        start = time.monotonic()
        try:
            with pytest.raises(WattwaechterConnectionError):
                await asyncio.wait_for(call(client), 5)
        finally:
            done.set()
        assert time.monotonic() - start < 4


async def test_long_body_beyond_request_timeout() -> None:
    """A long body that keeps coming is not cut off by the request timeout."""
    chunk = b"x" * 100

    async def reply(writer: asyncio.StreamWriter) -> None:
        writer.write(HEAD % (len(chunk) * 5))
        for _ in range(5):
            writer.write(chunk)
            await writer.drain()
            await asyncio.sleep(0.4)

    async with (
        _device(reply) as host,
        Wattwaechter(host, request_timeout=1) as client,
    ):
        assert await client.logs_ram() == (chunk * 5).decode()


def _busy(status: int, retry_after: str) -> Reply:
    """Reply with a status and a Retry-After header."""

    async def reply(writer: asyncio.StreamWriter) -> None:
        writer.write(
            f"HTTP/1.1 {status} Busy\r\nContent-Length: 0\r\n"
            f"Retry-After: {retry_after}\r\n\r\n".encode()
        )
        await writer.drain()

    return reply


async def test_retry_after_not_a_number() -> None:
    """A Retry-After that is a date does not raise ValueError."""
    reply = _busy(429, "Wed, 21 Oct 2026 07:28:00 GMT")
    async with _device(reply) as host, Wattwaechter(host, max_retries=1) as client:
        with pytest.raises(WattwaechterRateLimitError):
            await client.alive()


@pytest.mark.parametrize(
    ("status", "error"),
    [(429, WattwaechterRateLimitError), (503, WattwaechterConnectionError)],
)
async def test_no_wait_after_last_attempt(status: int, error: type[Exception]) -> None:
    """The last attempt raises at once instead of waiting for nothing."""
    async with (
        _device(_busy(status, "3")) as host,
        Wattwaechter(host, max_retries=1) as client,
    ):
        start = time.monotonic()
        with pytest.raises(error):
            await client.alive()
        assert time.monotonic() - start < 2


def _json(body: bytes) -> Reply:
    """Reply with a JSON body."""

    async def reply(writer: asyncio.StreamWriter) -> None:
        writer.write(HEAD % len(body) + body)
        await writer.drain()

    return reply


@pytest.mark.parametrize(
    ("body", "call"),
    [
        (b"[]", lambda c: c.alive()),
        (b"[]", lambda c: c.reboot()),
        (b"null", lambda c: c.settings()),
        (b'{"foo": 1}', lambda c: c.led()),
        (b'{"error": "x"}', lambda c: c.timezones()),
        (b'{"success": true}', lambda c: c.generate_tokens()),
        (b'{"gw": {"coils": "x"}}', lambda c: c.meter_data()),
    ],
)
async def test_unexpected_json(
    body: bytes, call: Callable[[Wattwaechter], Awaitable[object]]
) -> None:
    """JSON of an unexpected shape raises WattwaechterConnectionError."""
    async with _device(_json(body)) as host, Wattwaechter(host) as client:
        with pytest.raises(WattwaechterConnectionError):
            await call(client)


async def test_unknown_mqtt_state() -> None:
    """A state from newer firmware parses as UNKNOWN."""
    body = b'{"enabled": true, "state": "SOMETHING_NEW"}'
    async with _device(_json(body)) as host, Wattwaechter(host) as client:
        status = await client.mqtt_status()
    assert status.state is MqttState.UNKNOWN
    assert not status.connected


async def test_led_files_missing() -> None:
    """Missing files on the device have a status of their own."""
    body = (
        b'{"status": "FILES_MISSING", "priority": 8, "color": "red",'
        b' "mode": "blink", "enabled": true}'
    )
    async with _device(_json(body)) as host, Wattwaechter(host) as client:
        assert (await client.led()).status is LedStatus("FILES_MISSING")
    assert LedStatus("FILES_MISSING") is not LedStatus.UNKNOWN


async def test_rate_limit_is_a_connection_error() -> None:
    """Callers that handle the connection error cover the rate limit as well."""
    async with (
        _device(_busy(429, "3")) as host,
        Wattwaechter(host, max_retries=1) as client,
    ):
        with pytest.raises(WattwaechterConnectionError) as exc_info:
            await client.alive()
    assert isinstance(exc_info.value, WattwaechterRateLimitError)
    assert exc_info.value.retry_after == 3
