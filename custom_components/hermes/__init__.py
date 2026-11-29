"""Hermes integration for Home Assistant."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_API_KEY, CONF_NAME, CONF_VERIFY_SSL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import HermesAuthenticationError, HermesClient, HermesError
from .const import (
    CONF_BASE_URL,
    CONF_DEFAULT_PROFILE,
    CONF_MULTIPLEX_PROFILES,
    CONF_PROFILES,
    VALIDATION_TIMEOUT,
)

PLATFORMS = (Platform.CONVERSATION,)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Validate the default profile and set up the shared gateway client."""
    client = HermesClient(
        async_get_clientsession(hass),
        entry.data[CONF_BASE_URL],
        verify_ssl=entry.data[CONF_VERIFY_SSL],
        multiplex_profiles=entry.data.get(CONF_MULTIPLEX_PROFILES, True),
    )
    profile = entry.data[CONF_DEFAULT_PROFILE]
    key = next(
        item[CONF_API_KEY]
        for item in entry.data[CONF_PROFILES]
        if item[CONF_NAME] == profile
    )
    try:
        await client.validate(profile=profile, api_key=key, timeout=VALIDATION_TIMEOUT)
    except HermesAuthenticationError as err:
        raise ConfigEntryAuthFailed(
            "Default Hermes profile authentication failed"
        ) from err
    except HermesError as err:
        raise ConfigEntryNotReady("Could not validate the Hermes gateway") from err
    entry.runtime_data = client
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    subentries = _subentry_snapshot(entry)

    async def async_update_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Reload only when usages change; profile keys are read at request time."""
        nonlocal subentries
        updated = _subentry_snapshot(entry)
        if updated != subentries:
            subentries = updated
            await hass.config_entries.async_reload(entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(async_update_entry))
    return True


def _subentry_snapshot(entry: ConfigEntry) -> dict[str, tuple[str, dict]]:
    """Capture usage contents independently of mutable subentry objects."""
    return {
        subentry.subentry_id: (subentry.title, dict(subentry.data))
        for subentry in entry.subentries.values()
    }


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the entry without closing Home Assistant's shared session."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
