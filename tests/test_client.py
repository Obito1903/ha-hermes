"""Tests for the Hermes HTTP streaming client."""

import asyncio

import aiohttp
import pytest
from aiohttp import web

from custom_components.hermes.client import (
    ChatEvent,
    HermesAuthenticationError,
    HermesClient,
    HermesConnectionError,
    HermesHTTPError,
    HermesProtocolError,
    HermesStreamError,
    HermesTimeoutError,
)

pytestmark = pytest.mark.usefixtures("socket_enabled")

REQUEST = {
    "profile": "ha",
    "api_key": "test-key",
    "prompt": "Bonjour",
    "session_id": "ha-voice-123",
    "session_key": "ha:home:voice:user",
    "idempotency_key": "turn-123",
    "timeout": 1,
}


async def test_stream_chat_sends_request_and_streams_answer(aiohttp_server) -> None:
    """Keepalive, tool progress, and reasoning are not answer text."""
    received = {}

    async def handler(request: web.Request) -> web.StreamResponse:
        received["path"] = request.path
        received["authorization"] = request.headers["Authorization"]
        received["session_id"] = request.headers["X-Hermes-Session-Id"]
        received["session_key"] = request.headers["X-Hermes-Session-Key"]
        received["idempotency"] = request.headers["Idempotency-Key"]
        received["body"] = await request.json()
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        for part in (
            b": keepalive\r\n\r\nevent: hermes.tool.progress\r\n",
            b'data: {"tool":"light"}\r\n\r\n',
            b'data: {"choices":[{"index":0,"delta":{"reasoning_content":"private"}}]}\n\n',
            b'data: {"choices":[{"index":0,"delta":{"content":"Bon',
            b'jour"},"finish_reason":null}]}\n\n',
            b'data: {"choices":[{"index":0,"delta":{},\n',
            b'data: "finish_reason":"length"}],"error":{"message":"budget exhausted"}}\n\n',
            b"data: [DONE]\n\n",
        ):
            await response.write(part)
        return response

    app = web.Application()
    app.router.add_post("/prefix/p/ha/v1/chat/completions", handler)
    server = await aiohttp_server(app)
    async with aiohttp.ClientSession() as session:
        client = HermesClient(session, str(server.make_url("/prefix")))
        events = [
            event
            async for event in client.stream_chat(
                **REQUEST,
                instructions="Reply in French.",
                provider="example",
                model="example-model",
                model_options={"reasoning_effort": "low"},
            )
        ]

    assert events == [ChatEvent(content="Bonjour"), ChatEvent(finish_reason="length")]
    assert received == {
        "path": "/prefix/p/ha/v1/chat/completions",
        "authorization": "Bearer test-key",
        "session_id": "ha-voice-123",
        "session_key": "ha:home:voice:user",
        "idempotency": "turn-123",
        "body": {
            "model": "example-model",
            "provider": "example",
            "model_options": {"reasoning_effort": "low"},
            "stream": True,
            "messages": [
                {"role": "system", "content": "Reply in French."},
                {"role": "user", "content": "Bonjour"},
            ],
        },
    }


async def test_default_model_and_stop(aiohttp_server) -> None:
    """Without overrides, use the profile's default model."""
    received = {}

    async def handler(request: web.Request) -> web.Response:
        received.update(await request.json())
        return web.Response(
            body=(
                b'data: {"choices":[{"delta":{"content":"OK"},'
                b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            ),
            content_type="text/event-stream",
        )

    app = web.Application()
    app.router.add_post("/p/ha/v1/chat/completions", handler)
    server = await aiohttp_server(app)
    async with aiohttp.ClientSession() as session:
        client = HermesClient(session, str(server.make_url("/")))
        events = [event async for event in client.stream_chat(**REQUEST)]

    assert events == [ChatEvent(content="OK"), ChatEvent(finish_reason="stop")]
    assert received == {
        "model": "hermes-agent",
        "messages": [{"role": "user", "content": "Bonjour"}],
        "stream": True,
    }


@pytest.mark.parametrize(
    ("body", "exception", "code"),
    [
        (
            (
                b'data: {"choices":[{"delta":{},"finish_reason":"error"}],'
                b'"error":{"message":"admission_conflict"}}\n\ndata: [DONE]\n\n'
            ),
            HermesStreamError,
            "admission_conflict",
        ),
        (
            b'data: {"choices":[{"delta":{},"finish_reason":"cancelled"}]}\n\n',
            HermesStreamError,
            "cancelled",
        ),
        (
            b'data: {"error":{"message":"private server detail"}}\n\n',
            HermesStreamError,
            "stream_error",
        ),
        (b"data: not-json\n\n", HermesProtocolError, None),
        (b"data: [DONE]\n\n", HermesProtocolError, None),
        (
            b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
            HermesProtocolError,
            None,
        ),
    ],
)
async def test_stream_errors(aiohttp_server, body, exception, code) -> None:
    """A failed, invalid, or truncated stream cannot report success."""

    async def handler(request: web.Request) -> web.Response:
        return web.Response(body=body, content_type="text/event-stream")

    app = web.Application()
    app.router.add_post("/p/ha/v1/chat/completions", handler)
    server = await aiohttp_server(app)
    async with aiohttp.ClientSession() as session:
        client = HermesClient(session, str(server.make_url("/")))
        events = []
        with pytest.raises(exception) as exc_info:
            async for event in client.stream_chat(**REQUEST):
                events.append(event)
    assert not any(event.finish_reason for event in events)
    if code:
        assert exc_info.value.code == code


@pytest.mark.parametrize(
    ("status", "exception"),
    [(401, HermesAuthenticationError), (302, HermesHTTPError), (503, HermesHTTPError)],
)
async def test_http_errors_do_not_follow_redirects(aiohttp_server, status, exception):
    """Map HTTP errors without forwarding credentials or exposing response bodies."""

    async def handler(request: web.Request) -> web.Response:
        return web.Response(
            status=status, text="private", headers={"Location": "/other"}
        )

    app = web.Application()
    app.router.add_post("/p/ha/v1/chat/completions", handler)
    server = await aiohttp_server(app)
    async with aiohttp.ClientSession() as session:
        client = HermesClient(session, str(server.make_url("/")))
        with pytest.raises(exception) as exc_info:
            _ = [event async for event in client.stream_chat(**REQUEST)]
    assert exc_info.value.status == status
    assert "private" not in str(exc_info.value)


async def test_timeout_is_mapped(aiohttp_server) -> None:
    """Slow gateways fail with a distinct timeout error."""

    async def handler(request: web.Request) -> web.Response:
        await asyncio.sleep(0.1)
        return web.Response()

    app = web.Application()
    app.router.add_post("/p/ha/v1/chat/completions", handler)
    server = await aiohttp_server(app)
    async with aiohttp.ClientSession() as session:
        client = HermesClient(session, str(server.make_url("/")))
        with pytest.raises(HermesTimeoutError):
            _ = [
                event
                async for event in client.stream_chat(**(REQUEST | {"timeout": 0.01}))
            ]


async def test_connection_error_is_mapped(unused_tcp_port) -> None:
    """Unreachable gateways report a connection error."""
    async with aiohttp.ClientSession() as session:
        client = HermesClient(session, f"http://127.0.0.1:{unused_tcp_port}")
        with pytest.raises(HermesConnectionError):
            _ = [event async for event in client.stream_chat(**REQUEST)]


@pytest.mark.parametrize(
    "override",
    [
        {"profile": "../other"},
        {"profile": "other/profile"},
        {"model": "example-model"},
        {"timeout": 0},
    ],
)
async def test_rejects_invalid_requests_before_http(override) -> None:
    """Reject unsafe paths and model overrides that Hermes would ignore."""
    async with aiohttp.ClientSession() as session:
        client = HermesClient(session, "http://127.0.0.1:1")
        with pytest.raises(ValueError):
            _ = [event async for event in client.stream_chat(**(REQUEST | override))]
