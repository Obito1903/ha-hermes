"""Diagnostics for the Hermes integration."""

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, CONF_NAME, CONF_TIMEOUT, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant

from .const import (
    CONF_BASE_URL,
    CONF_DEFAULT_PROFILE,
    CONF_INSTRUCTIONS,
    CONF_KIND,
    CONF_MODEL,
    CONF_MULTIPLEX_PROFILES,
    CONF_PROFILE,
    CONF_PROFILES,
    CONF_PROVIDER,
    CONF_REASONING_EFFORT,
    CONF_SESSION_IDLE,
    CONF_STYLE,
)

_REDACT = {
    CONF_API_KEY,
    CONF_BASE_URL,
    CONF_DEFAULT_PROFILE,
    CONF_INSTRUCTIONS,
    CONF_NAME,
    CONF_PROFILE,
}
_USAGE_FIELDS = {
    CONF_PROFILE,
    CONF_KIND,
    CONF_PROVIDER,
    CONF_MODEL,
    CONF_REASONING_EFFORT,
    CONF_INSTRUCTIONS,
    CONF_STYLE,
    CONF_TIMEOUT,
    CONF_SESSION_IDLE,
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return settings useful for troubleshooting without credentials or prompts."""
    profiles = entry.data.get(CONF_PROFILES, [])
    gateway = {
        key: entry.data[key]
        for key in (
            CONF_BASE_URL,
            CONF_VERIFY_SSL,
            CONF_DEFAULT_PROFILE,
            CONF_MULTIPLEX_PROFILES,
        )
        if key in entry.data
    }
    gateway[CONF_PROFILES] = [
        {key: profile[key] for key in (CONF_NAME, CONF_API_KEY) if key in profile}
        for profile in profiles
    ]

    return {
        "entry_version": f"{entry.version}.{entry.minor_version}",
        "state": entry.state.value,
        "gateway": async_redact_data(gateway, _REDACT),
        "usages": [
            {
                "type": subentry.subentry_type,
                "profile_allowlisted": subentry.data.get(CONF_PROFILE) is not None
                and any(
                    profile.get(CONF_NAME) == subentry.data[CONF_PROFILE]
                    for profile in profiles
                ),
                "data": async_redact_data(
                    {
                        key: value
                        for key, value in subentry.data.items()
                        if key in _USAGE_FIELDS
                    },
                    _REDACT,
                ),
            }
            for subentry in entry.subentries.values()
        ],
    }
