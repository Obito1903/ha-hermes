"""Conversation agents backed by Hermes."""

import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Literal
from uuid import uuid4

from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import CONF_API_KEY, CONF_NAME, CONF_TIMEOUT, MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry,
    device_registry,
    entity_registry,
    instance_id,
    intent,
)
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util import dt as dt_util

from .client import (
    HermesAuthenticationError,
    HermesError,
    HermesProtocolError,
    HermesTimeoutError,
)
from .const import (
    CONF_INSTRUCTIONS,
    CONF_KIND,
    CONF_MODEL,
    CONF_PROFILE,
    CONF_PROFILES,
    CONF_PROVIDER,
    CONF_REASONING_EFFORT,
    CONF_REAUTH_PROFILE,
    CONF_SESSION_IDLE,
    CONF_STYLE,
    DOMAIN,
    SUBENTRY_USAGE,
)

_LOGGER = logging.getLogger(__name__)
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Create an agent for each conversation usage."""
    for subentry in entry.subentries.values():
        if (
            subentry.subentry_type == SUBENTRY_USAGE
            and subentry.data[CONF_KIND] == "conversation"
        ):
            async_add_entities(
                [HermesConversationEntity(entry, subentry)],
                config_subentry_id=subentry.subentry_id,
            )


class HermesConversationEntity(conversation.ConversationEntity):
    """A conversation usage with server-side Hermes history."""

    _attr_supports_streaming = True

    def __init__(self, entry: ConfigEntry, subentry: ConfigSubentry) -> None:
        """Initialize the usage."""
        self._entry = entry
        self._subentry = subentry
        self._attr_unique_id = subentry.subentry_id
        self._attr_name = subentry.title
        self._sessions: dict[tuple[str, str], tuple[str, float]] = {}

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Support all languages understood by Hermes."""
        return MATCH_ALL

    async def _async_handle_message(
        self, user_input: conversation.ConversationInput, chat_log: conversation.ChatLog
    ) -> conversation.ConversationResult:
        """Stream a single new user turn to Hermes."""
        options = self._subentry.data
        profile = options[CONF_PROFILE]
        api_key = next(
            (
                item[CONF_API_KEY]
                for item in self._entry.data[CONF_PROFILES]
                if item[CONF_NAME] == profile
            ),
            None,
        )
        if api_key is None:
            _LOGGER.warning(
                "Conversation usage references a profile that is not allowlisted"
            )
            return await self._error_result(user_input, chat_log, "profile_not_allowed")

        identity = (
            user_input.context.user_id
            or user_input.device_id
            or user_input.satellite_id
            or "anonymous"
        )
        instance = await instance_id.async_get(self.hass)
        session_key = hashlib.sha256(
            json.dumps(
                [instance, self._entry.entry_id, self._subentry.subentry_id, identity]
            ).encode()
        ).hexdigest()
        now = time.monotonic()
        idle = options[CONF_SESSION_IDLE]
        self._sessions = {
            key: value for key, value in self._sessions.items() if now - value[1] < idle
        }
        session_index = (chat_log.conversation_id, session_key)
        session_id = self._sessions.get(session_index, (uuid4().hex, now))[0]
        self._sessions[session_index] = (session_id, now)

        context = await self._context_preamble(user_input)
        instructions = [options.get(CONF_INSTRUCTIONS, ""), context]
        if user_input.extra_system_prompt:
            instructions.append(user_input.extra_system_prompt)
        if options[CONF_STYLE] == "speech":
            instructions.append(
                "Reply in the user's language using one or two concise sentences, "
                "plain text, and no markdown."
            )
        effort = options.get(CONF_REASONING_EFFORT)

        async def deltas() -> AsyncIterator[conversation.AssistantContentDeltaDict]:
            has_content = False
            yield {"role": "assistant"}
            async for event in self._entry.runtime_data.stream_chat(
                profile=profile,
                api_key=api_key,
                prompt=user_input.text,
                session_id=session_id,
                session_key=session_key,
                idempotency_key=uuid4().hex,
                timeout=options[CONF_TIMEOUT],
                instructions="\n".join(part for part in instructions if part),
                provider=options.get(CONF_PROVIDER),
                model=options.get(CONF_MODEL),
                model_options={"reasoning_effort": effort} if effort else None,
            ):
                if event.content is not None:
                    has_content = has_content or bool(event.content.strip())
                    yield {"content": event.content}
            if not has_content:
                raise HermesProtocolError("Hermes returned an empty answer")

        try:
            async for _ in chat_log.async_add_delta_content_stream(
                self.entity_id, deltas()
            ):
                pass
        except HermesAuthenticationError:
            self._entry.async_start_reauth(
                self.hass, data={CONF_REAUTH_PROFILE: profile}
            )
            return await self._error_result(user_input, chat_log, "authentication")
        except HermesTimeoutError:
            return await self._error_result(user_input, chat_log, "timeout")
        except HermesError as err:
            _LOGGER.warning("Hermes conversation failed (%s)", type(err).__name__)
            return await self._error_result(user_input, chat_log, "gateway_error")
        finally:
            self._sessions[session_index] = (session_id, time.monotonic())

        return conversation.async_get_result_from_chat_log(user_input, chat_log)

    async def _context_preamble(
        self, user_input: conversation.ConversationInput
    ) -> str:
        """Describe the caller and local context when known."""
        parts = [f"Home Assistant local time: {dt_util.now().isoformat()}"]
        if user_input.context.user_id and (
            user := await self.hass.auth.async_get_user(user_input.context.user_id)
        ):
            parts.append(f"User: {user.name}")
        area_id = None
        if user_input.satellite_id and (
            entity := entity_registry.async_get(self.hass).async_get(
                user_input.satellite_id
            )
        ):
            area_id = entity_registry.async_get_effective_area_id(self.hass, entity)
        if (
            not area_id
            and user_input.device_id
            and (
                device := device_registry.async_get(self.hass).async_get(
                    user_input.device_id
                )
            )
        ):
            area_id = device_registry.async_get_effective_area_id(self.hass, device)
        if area_id and (
            area := area_registry.async_get(self.hass).async_get_area(area_id)
        ):
            parts.append(f"Device area: {area.name}")
        return "\n".join(parts)

    async def _error_result(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
        key: str,
    ) -> conversation.ConversationResult:
        """Return a short translated error without exposing gateway details."""
        translations = await async_get_translations(
            self.hass, user_input.language, "exceptions", {DOMAIN}
        )
        message = translations[f"component.{DOMAIN}.exceptions.{key}.message"]

        async def error_delta() -> AsyncIterator[
            conversation.AssistantContentDeltaDict
        ]:
            yield {"role": "assistant", "content": message}

        async for _ in chat_log.async_add_delta_content_stream(
            self.entity_id, error_delta()
        ):
            pass
        response = intent.IntentResponse(language=user_input.language)
        response.async_set_error(intent.IntentResponseErrorCode.UNKNOWN, message)
        return conversation.ConversationResult(
            response=response, conversation_id=chat_log.conversation_id
        )
