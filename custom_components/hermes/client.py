"""Asynchronous client for the Hermes chat completions API."""

import json
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any

import aiohttp
from yarl import URL


class HermesError(Exception):
    """Base class for errors communicating with Hermes."""


class HermesConnectionError(HermesError):
    """The gateway could not be reached."""


class HermesTimeoutError(HermesError):
    """The gateway request timed out."""


class HermesHTTPError(HermesError):
    """The gateway rejected an HTTP request."""

    def __init__(self, status: int) -> None:
        """Store the HTTP status without exposing the response body."""
        self.status = status
        super().__init__(f"Hermes returned HTTP {status}")


class HermesAuthenticationError(HermesHTTPError):
    """The profile's API key was rejected."""


class HermesProtocolError(HermesError):
    """The gateway returned an invalid or incomplete response."""


class HermesStreamError(HermesError):
    """The gateway reported an unsuccessful turn."""

    def __init__(self, code: str) -> None:
        """Store a safe, recognized error code."""
        self.code = code
        super().__init__(f"Hermes stream failed: {code}")


@dataclass(frozen=True, slots=True)
class ChatEvent:
    """An answer delta or a successful terminal reason."""

    content: str | None = None
    finish_reason: str | None = None


def validate_profile(profile: str) -> None:
    """Reject profile names that cannot safely be used as a path segment."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", profile):
        raise ValueError("Invalid Hermes profile name")


def normalize_base_url(base_url: str) -> URL:
    """Validate and normalize a gateway URL."""
    url = URL(base_url.strip())
    if (
        url.scheme not in ("http", "https")
        or not url.host
        or url.user is not None
        or url.query_string
        or url.fragment
    ):
        raise ValueError("Gateway URL must be an HTTP(S) URL without credentials")
    _ = url.port
    return URL(str(url).rstrip("/"))


class HermesClient:
    """Talk to a gateway using Home Assistant's shared aiohttp session."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        *,
        verify_ssl: bool = True,
        multiplex_profiles: bool = True,
    ) -> None:
        """Set up the client without owning the shared session."""
        self._session = session
        self._base_url = normalize_base_url(base_url)
        self._ssl = None if verify_ssl else False
        self._multiplex_profiles = multiplex_profiles

    def _profile_url(self, profile: str) -> URL:
        """Return the API root for the selected profile."""
        return (
            self._base_url / "p" / profile
            if self._multiplex_profiles
            else self._base_url
        )

    async def validate(self, *, profile: str, api_key: str, timeout: float) -> None:
        """Check gateway health and authenticate the requested profile."""
        validate_profile(profile)
        if not api_key or timeout <= 0:
            raise ValueError("An API key and positive timeout are required")

        if not self._multiplex_profiles:
            models = await self._get_json(
                self._base_url / "v1" / "models", api_key=api_key, timeout=timeout
            )
            if not isinstance(models.get("data"), list):
                raise HermesProtocolError("Invalid model list")
            return

        health = await self._get_json(self._base_url / "health", timeout=timeout)
        if health.get("status") != "ok":
            raise HermesProtocolError("Gateway health check did not report ok")

        capabilities = await self._get_json(
            self._profile_url(profile) / "v1" / "capabilities",
            api_key=api_key,
            timeout=timeout,
        )
        if not isinstance(capabilities.get("features"), dict):
            raise HermesProtocolError("Invalid gateway capabilities")

    async def model_options(
        self, *, profile: str, api_key: str, timeout: float
    ) -> dict[str, list[str]]:
        """Return the gateway's provider and model inventory for a profile."""
        validate_profile(profile)
        if not api_key or timeout <= 0:
            raise ValueError("An API key and positive timeout are required")
        response = await self._get_json(
            self._profile_url(profile) / "api" / "model" / "options",
            api_key=api_key,
            timeout=timeout,
        )
        providers = response.get("providers")
        if not isinstance(providers, list):
            raise HermesProtocolError("Invalid model options")
        result: dict[str, list[str]] = {}
        for item in providers:
            if not isinstance(item, dict):
                raise HermesProtocolError("Invalid model provider")
            slug = item.get("slug")
            models = item.get("models")
            if (
                not isinstance(slug, str)
                or not slug
                or not isinstance(models, list)
                or not all(isinstance(model, str) and model for model in models)
            ):
                raise HermesProtocolError("Invalid model provider")
            result[slug] = sorted(set(result.get(slug, []) + models))
        return result

    async def _get_json(
        self, url: URL, *, timeout: float, api_key: str | None = None
    ) -> dict[str, Any]:
        """Fetch a JSON object without following redirects or exposing errors."""
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else None
        try:
            async with self._session.get(
                url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
                ssl=self._ssl,
                allow_redirects=False,
            ) as response:
                if response.status == 401 and api_key:
                    raise HermesAuthenticationError(response.status)
                if response.status != 200:
                    raise HermesHTTPError(response.status)
                try:
                    data = await response.json()
                except (
                    aiohttp.ContentTypeError,
                    json.JSONDecodeError,
                    UnicodeDecodeError,
                ) as err:
                    raise HermesProtocolError("Invalid JSON response") from err
        except TimeoutError as err:
            raise HermesTimeoutError("Hermes request timed out") from err
        except aiohttp.ClientError as err:
            raise HermesConnectionError("Could not communicate with Hermes") from err
        if not isinstance(data, dict):
            raise HermesProtocolError("Expected a JSON object")
        return data

    async def stream_chat(
        self,
        *,
        profile: str,
        api_key: str,
        prompt: str,
        session_id: str,
        session_key: str,
        idempotency_key: str,
        timeout: float,
        instructions: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        model_options: Mapping[str, Any] | None = None,
    ) -> AsyncIterator[ChatEvent]:
        """Stream a single turn; conversation history stays on the server."""
        validate_profile(profile)
        if not api_key or not prompt or not session_id or not session_key:
            raise ValueError("API key, prompt, and session identifiers are required")
        if not idempotency_key or timeout <= 0:
            raise ValueError("A turn idempotency key and positive timeout are required")
        if model and not provider:
            raise ValueError("A model override requires a provider")

        messages = []
        if instructions:
            messages.append({"role": "system", "content": instructions})
        messages.append({"role": "user", "content": prompt})
        payload: dict[str, Any] = {
            "model": model or "hermes-agent",
            "messages": messages,
            "stream": True,
        }
        if provider:
            payload["provider"] = provider
        if model_options:
            payload["model_options"] = dict(model_options)

        headers = {
            "Authorization": f"Bearer {api_key}",
            "X-Hermes-Session-Id": session_id,
            "X-Hermes-Session-Key": session_key,
            "Idempotency-Key": idempotency_key,
        }
        url = self._profile_url(profile) / "v1" / "chat" / "completions"
        try:
            async with self._session.post(
                url,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
                ssl=self._ssl,
                allow_redirects=False,
            ) as response:
                if response.status == 401:
                    raise HermesAuthenticationError(response.status)
                if response.status != 200:
                    raise HermesHTTPError(response.status)
                if response.content_type != "text/event-stream":
                    raise HermesProtocolError("Expected an SSE response")
                async for event in _chat_events(response.content):
                    yield event
        except TimeoutError as err:
            raise HermesTimeoutError("Hermes request timed out") from err
        except aiohttp.ClientError as err:
            raise HermesConnectionError("Could not communicate with Hermes") from err


async def _sse_events(
    content: aiohttp.StreamReader,
) -> AsyncIterator[tuple[str, str]]:
    """Parse SSE frames, including multiline data and keepalive comments."""
    event_type = ""
    data: list[str] = []
    async for raw_line in content:
        try:
            line = raw_line.decode("utf-8").rstrip("\r\n")
        except UnicodeDecodeError as err:
            raise HermesProtocolError("Invalid SSE encoding") from err
        if not line:
            if data:
                yield event_type, "\n".join(data)
            event_type = ""
            data = []
        elif not line.startswith(":"):
            field, _, value = line.partition(":")
            value = value.removeprefix(" ")
            if field == "event":
                event_type = value
            elif field == "data":
                data.append(value)


async def _chat_events(content: aiohttp.StreamReader) -> AsyncIterator[ChatEvent]:
    """Convert chat completion frames into answer and terminal events."""
    finish_reason: str | None = None
    async for event_type, data in _sse_events(content):
        if event_type == "hermes.tool.progress":
            continue
        if data == "[DONE]":
            if finish_reason is None:
                raise HermesProtocolError("Stream ended without a finish reason")
            yield ChatEvent(finish_reason=finish_reason)
            return
        try:
            chunk = json.loads(data)
        except json.JSONDecodeError as err:
            raise HermesProtocolError("Invalid JSON in chat stream") from err
        if not isinstance(chunk, dict):
            raise HermesProtocolError("Invalid chat stream chunk")

        error = chunk.get("error")
        if isinstance(error, dict) and error.get("message") == "admission_conflict":
            raise HermesStreamError("admission_conflict")
        choices = chunk.get("choices")
        if not isinstance(choices, list):
            if error is not None:
                raise HermesStreamError("stream_error")
            raise HermesProtocolError("Chat stream chunk has no choices")
        if error is not None and not any(
            isinstance(choice, dict)
            and choice.get("index", 0) == 0
            and choice.get("finish_reason") == "length"
            for choice in choices
        ):
            raise HermesStreamError("stream_error")
        for choice in choices:
            if not isinstance(choice, dict):
                raise HermesProtocolError("Invalid chat stream choice")
            if choice.get("index", 0) != 0:
                continue
            if finish_reason is not None:
                raise HermesProtocolError("Chat stream continued after completion")
            delta = choice.get("delta", {})
            if not isinstance(delta, dict):
                raise HermesProtocolError("Invalid chat stream delta")
            text = delta.get("content")
            if text is not None:
                if not isinstance(text, str):
                    raise HermesProtocolError("Invalid chat stream content")
                if text:
                    yield ChatEvent(content=text)
            reason = choice.get("finish_reason")
            if reason in ("error", "cancelled"):
                raise HermesStreamError(reason)
            if reason is not None:
                if reason not in ("stop", "length"):
                    raise HermesProtocolError("Unknown chat stream finish reason")
                finish_reason = reason
    raise HermesProtocolError("Chat stream ended before [DONE]")
