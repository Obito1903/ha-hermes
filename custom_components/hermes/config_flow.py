"""Configuration and profile allowlist flows for Hermes."""

import math
from collections.abc import Mapping
from typing import Any

import probatio
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_API_KEY, CONF_NAME, CONF_TIMEOUT, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    NumberSelector,
    NumberSelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .client import (
    HermesAuthenticationError,
    HermesClient,
    HermesConnectionError,
    HermesHTTPError,
    HermesProtocolError,
    HermesTimeoutError,
    normalize_base_url,
    validate_profile,
)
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
    CONF_REAUTH_PROFILE,
    CONF_SESSION_IDLE,
    CONF_STYLE,
    DEFAULT_PROFILE,
    DEFAULT_SESSION_IDLE,
    DEFAULT_TIMEOUT,
    DOMAIN,
    SUBENTRY_USAGE,
    VALIDATION_TIMEOUT,
)

KEY_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))

USER_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_BASE_URL): str,
        probatio.Required(CONF_VERIFY_SSL, default=True): bool,
        probatio.Required(CONF_MULTIPLEX_PROFILES, default=True): bool,
        probatio.Required(CONF_NAME, default=DEFAULT_PROFILE): str,
        probatio.Required(probatio.Secret(CONF_API_KEY)): KEY_SELECTOR,
    }
)
PROFILE_SCHEMA = probatio.Schema(
    {
        probatio.Required(CONF_NAME): str,
        probatio.Required(probatio.Secret(CONF_API_KEY)): KEY_SELECTOR,
    }
)
KEY_SCHEMA = probatio.Schema(
    {probatio.Required(probatio.Secret(CONF_API_KEY)): KEY_SELECTOR}
)


async def _validate(
    hass: HomeAssistant,
    base_url: str,
    verify_ssl: bool,
    profile: str,
    api_key: str,
    multiplex_profiles: bool,
) -> str | None:
    """Validate connection details and return a safe, localized error key."""
    try:
        client = HermesClient(
            async_get_clientsession(hass),
            base_url,
            verify_ssl=verify_ssl,
            multiplex_profiles=multiplex_profiles,
        )
        await client.validate(
            profile=profile, api_key=api_key, timeout=VALIDATION_TIMEOUT
        )
    except HermesAuthenticationError:
        return "invalid_auth"
    except HermesTimeoutError:
        return "timeout"
    except HermesConnectionError:
        return "cannot_connect"
    except HermesHTTPError, HermesProtocolError:
        return "invalid_response"
    return None


def _input_errors(profile: str, api_key: str) -> dict[str, str]:
    """Validate profile names and keys before sending a request."""
    errors = {}
    try:
        validate_profile(profile)
    except ValueError:
        errors[CONF_NAME] = "invalid_profile"
    if not api_key.strip() or any(
        ord(char) < 32 or ord(char) == 127 for char in api_key
    ):
        errors[CONF_API_KEY] = "invalid_key"
    return errors


class HermesConfigFlow(ConfigFlow, domain=DOMAIN):
    """Configure one gateway and its restricted default profile."""

    VERSION = 1
    _reauth_profile: str

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Create the profile allowlist options flow."""
        return HermesOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Expose named usages on each gateway."""
        return {SUBENTRY_USAGE: HermesUsageFlow}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate and create a gateway entry."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _input_errors(user_input[CONF_NAME], user_input[CONF_API_KEY])
            try:
                base_url = str(normalize_base_url(user_input[CONF_BASE_URL]))
            except ValueError:
                errors[CONF_BASE_URL] = "invalid_url"
            if not errors:
                await self.async_set_unique_id(base_url)
                self._abort_if_unique_id_configured()
                error = await _validate(
                    self.hass,
                    base_url,
                    user_input[CONF_VERIFY_SSL],
                    user_input[CONF_NAME],
                    user_input[CONF_API_KEY],
                    user_input[CONF_MULTIPLEX_PROFILES],
                )
                if error:
                    errors["base"] = error
                else:
                    return self.async_create_entry(
                        title=base_url,
                        data={
                            CONF_BASE_URL: base_url,
                            CONF_VERIFY_SSL: user_input[CONF_VERIFY_SSL],
                            CONF_MULTIPLEX_PROFILES: user_input[
                                CONF_MULTIPLEX_PROFILES
                            ],
                            CONF_DEFAULT_PROFILE: user_input[CONF_NAME],
                            CONF_PROFILES: [
                                {
                                    CONF_NAME: user_input[CONF_NAME],
                                    CONF_API_KEY: user_input[CONF_API_KEY],
                                }
                            ],
                        },
                    )
        return self.async_show_form(
            step_id="user", data_schema=USER_SCHEMA, errors=errors
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Select the failed profile, falling back to the default during setup."""
        entry = self._get_reauth_entry()
        self._reauth_profile = entry_data.get(
            CONF_REAUTH_PROFILE, entry.data[CONF_DEFAULT_PROFILE]
        )
        if not any(
            item[CONF_NAME] == self._reauth_profile
            for item in entry.data[CONF_PROFILES]
        ):
            return self.async_abort(reason="profile_not_found")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate and replace only the failed profile's key."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _input_errors(self._reauth_profile, user_input[CONF_API_KEY])
            if not errors:
                error = await _validate(
                    self.hass,
                    entry.data[CONF_BASE_URL],
                    entry.data[CONF_VERIFY_SSL],
                    self._reauth_profile,
                    user_input[CONF_API_KEY],
                    entry.data.get(CONF_MULTIPLEX_PROFILES, True),
                )
                if error:
                    errors["base"] = error
                else:
                    profiles = [
                        {**item, CONF_API_KEY: user_input[CONF_API_KEY]}
                        if item[CONF_NAME] == self._reauth_profile
                        else item
                        for item in entry.data[CONF_PROFILES]
                    ]
                    if entry.state is not ConfigEntryState.LOADED:
                        return self.async_update_reload_and_abort(
                            entry, data_updates={CONF_PROFILES: profiles}
                        )
                    return self.async_update_and_abort(
                        entry, data_updates={CONF_PROFILES: profiles}
                    )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=KEY_SCHEMA,
            errors=errors,
            description_placeholders={"profile": self._reauth_profile},
        )


class HermesOptionsFlow(OptionsFlow):
    """Add explicitly approved profiles to the gateway allowlist."""

    _candidate: dict[str, str]

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect a profile and its key without contacting it."""
        if not self.config_entry.data.get(CONF_MULTIPLEX_PROFILES, True):
            return self.async_abort(reason="single_profile")
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = _input_errors(user_input[CONF_NAME], user_input[CONF_API_KEY])
            if any(
                item[CONF_NAME] == user_input[CONF_NAME]
                for item in self.config_entry.data[CONF_PROFILES]
            ):
                errors[CONF_NAME] = "profile_exists"
            if not errors:
                self._candidate = user_input
                return await self.async_step_confirm()
        return self.async_show_form(
            step_id="init", data_schema=PROFILE_SCHEMA, errors=errors
        )

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Require explicit approval before contacting or adding a profile."""
        errors: dict[str, str] = {}
        if user_input is not None:
            entry = self.config_entry
            if any(
                item[CONF_NAME] == self._candidate[CONF_NAME]
                for item in entry.data[CONF_PROFILES]
            ):
                return self.async_abort(reason="profile_exists")
            error = await _validate(
                self.hass,
                entry.data[CONF_BASE_URL],
                entry.data[CONF_VERIFY_SSL],
                self._candidate[CONF_NAME],
                self._candidate[CONF_API_KEY],
                entry.data.get(CONF_MULTIPLEX_PROFILES, True),
            )
            if error:
                return self.async_show_form(
                    step_id="init",
                    data_schema=PROFILE_SCHEMA,
                    errors={"base": error},
                )
            else:
                if any(
                    item[CONF_NAME] == self._candidate[CONF_NAME]
                    for item in entry.data[CONF_PROFILES]
                ):
                    return self.async_abort(reason="profile_exists")
                self.hass.config_entries.async_update_entry(
                    entry,
                    data={
                        **entry.data,
                        CONF_PROFILES: [*entry.data[CONF_PROFILES], self._candidate],
                    },
                )
                return self.async_create_entry(title="", data=dict(entry.options))
        return self.async_show_form(
            step_id="confirm",
            data_schema=probatio.Schema({}),
            errors=errors,
            description_placeholders={"profile": self._candidate[CONF_NAME]},
        )


class HermesUsageFlow(ConfigSubentryFlow):
    """Create and reconfigure named usages of allowlisted profiles."""

    def __init__(self) -> None:
        """Initialize the in-progress usage."""
        self._draft: dict[str, Any] = {}
        self._inventory: dict[str, list[str]] | None = None
        self._model_profile: str | None = None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Start a new usage."""
        self._draft = {
            CONF_PROFILE: self._get_entry().data[CONF_DEFAULT_PROFILE],
            CONF_KIND: "conversation",
            CONF_STYLE: "rich",
            CONF_TIMEOUT: DEFAULT_TIMEOUT,
            CONF_SESSION_IDLE: DEFAULT_SESSION_IDLE,
        }
        self._model_profile = self._draft[CONF_PROFILE]
        return await self.async_step_init()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Start editing an existing usage."""
        subentry = self._get_reconfigure_subentry()
        self._draft = dict(subentry.data) | {CONF_NAME: subentry.title}
        self._model_profile = self._draft[CONF_PROFILE]
        return await self.async_step_init()

    def _allowed_profiles(self) -> dict[str, str]:
        """Return the current admin-managed profile allowlist."""
        return {
            item[CONF_NAME]: item[CONF_API_KEY]
            for item in self._get_entry().data[CONF_PROFILES]
        }

    def _name_in_use(self, name: str) -> bool:
        """Prevent ambiguous usage names within the gateway."""
        editing_id = (
            self._get_reconfigure_subentry().subentry_id
            if self.source == "reconfigure"
            else None
        )
        return any(
            subentry.subentry_type == SUBENTRY_USAGE
            and subentry.subentry_id != editing_id
            and subentry.title.casefold() == name.casefold()
            for subentry in self._get_entry().subentries.values()
        )

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Collect usage settings before contacting the chosen profile."""
        entry = self._get_entry()
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        profiles = self._allowed_profiles()
        errors: dict[str, str] = {}
        if user_input is not None:
            name = user_input[CONF_NAME].strip()
            if not name:
                errors[CONF_NAME] = "invalid_name"
            elif self._name_in_use(name):
                errors[CONF_NAME] = "name_exists"
            if user_input[CONF_PROFILE] not in profiles:
                errors[CONF_PROFILE] = "profile_not_allowed"
            for key in (CONF_TIMEOUT, CONF_SESSION_IDLE):
                if not math.isfinite(user_input[key]) or user_input[key] <= 0:
                    errors[key] = "invalid_duration"
            if not errors:
                previous_models = {
                    key: self._draft[key]
                    for key in (CONF_PROVIDER, CONF_MODEL)
                    if key in self._draft
                }
                self._draft = previous_models | user_input | {CONF_NAME: name}
                if self._model_profile != user_input[CONF_PROFILE]:
                    self._draft.pop(CONF_PROVIDER, None)
                    self._draft.pop(CONF_MODEL, None)
                self._model_profile = user_input[CONF_PROFILE]
                self._inventory = None
                if user_input[CONF_PROFILE] != entry.data[CONF_DEFAULT_PROFILE] and (
                    self.source == "user"
                    or user_input[CONF_PROFILE]
                    != self._get_reconfigure_subentry().data[CONF_PROFILE]
                ):
                    return await self.async_step_confirm()
                return await self.async_step_provider()
            self._draft.update(user_input)

        schema = probatio.Schema(
            {
                probatio.Required(CONF_NAME): str,
                probatio.Required(CONF_PROFILE): SelectSelector(
                    SelectSelectorConfig(
                        options=list(profiles), mode=SelectSelectorMode.DROPDOWN
                    )
                ),
                probatio.Required(CONF_KIND): SelectSelector(
                    SelectSelectorConfig(
                        options=["conversation", "task"],
                        translation_key="usage_kind",
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                probatio.Required(CONF_STYLE): SelectSelector(
                    SelectSelectorConfig(
                        options=["speech", "rich"],
                        translation_key="usage_style",
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                probatio.Optional(CONF_REASONING_EFFORT): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            "none",
                            "minimal",
                            "low",
                            "medium",
                            "high",
                            "xhigh",
                            "max",
                            "ultra",
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                probatio.Optional(CONF_INSTRUCTIONS): TextSelector(
                    TextSelectorConfig(multiline=True)
                ),
                probatio.Required(CONF_TIMEOUT): NumberSelector(
                    NumberSelectorConfig(min=1, unit_of_measurement="s")
                ),
                probatio.Required(CONF_SESSION_IDLE): NumberSelector(
                    NumberSelectorConfig(min=1, unit_of_measurement="s")
                ),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, self._draft),
            errors=errors,
        )

    async def async_step_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Confirm the use of a non-default profile for this usage."""
        if user_input is not None:
            if self._draft[CONF_PROFILE] not in self._allowed_profiles():
                return self.async_abort(reason="profile_not_allowed")
            return await self.async_step_provider()
        return self.async_show_form(
            step_id="confirm",
            data_schema=probatio.Schema({}),
            description_placeholders={"profile": self._draft[CONF_PROFILE]},
        )

    async def async_step_provider(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Discover providers, allowing manual entry if discovery fails."""
        errors: dict[str, str] = {}
        if self._inventory is None and not self._get_entry().data.get(
            CONF_MULTIPLEX_PROFILES, True
        ):
            if self._draft[CONF_PROFILE] not in self._allowed_profiles():
                return self.async_abort(reason="profile_not_allowed")
            self._inventory = {}
        if self._inventory is None:
            entry = self._get_entry()
            profile = self._draft[CONF_PROFILE]
            profiles = self._allowed_profiles()
            if profile not in profiles:
                return self.async_abort(reason="profile_not_allowed")
            client = HermesClient(
                async_get_clientsession(self.hass),
                entry.data[CONF_BASE_URL],
                verify_ssl=entry.data[CONF_VERIFY_SSL],
                multiplex_profiles=entry.data.get(CONF_MULTIPLEX_PROFILES, True),
            )
            try:
                self._inventory = await client.model_options(
                    profile=profile,
                    api_key=profiles[profile],
                    timeout=VALIDATION_TIMEOUT,
                )
            except HermesAuthenticationError:
                entry.async_start_reauth(self.hass, data={CONF_REAUTH_PROFILE: profile})
                return self.async_abort(reason="reauth_required")
            except HermesTimeoutError:
                errors["base"] = "timeout"
            except HermesConnectionError:
                errors["base"] = "cannot_connect"
            except HermesHTTPError as err:
                errors["base"] = (
                    "discovery_unavailable"
                    if err.status in (404, 405, 501)
                    else "invalid_response"
                )
            except HermesProtocolError:
                errors["base"] = "invalid_response"
            if self._inventory is None:
                self._inventory = {}

        if user_input is not None:
            provider = user_input.get(CONF_PROVIDER, "").strip()
            if provider != self._draft.get(CONF_PROVIDER, ""):
                self._draft.pop(CONF_MODEL, None)
            if not provider:
                self._draft.pop(CONF_PROVIDER, None)
                self._draft.pop(CONF_MODEL, None)
                return self._finish()
            self._draft[CONF_PROVIDER] = provider
            return await self.async_step_model()

        provider_selector: type[str] | SelectSelector = (
            SelectSelector(
                SelectSelectorConfig(
                    options=sorted(self._inventory),
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
            if self._inventory
            else str
        )
        schema = probatio.Schema({probatio.Optional(CONF_PROVIDER): provider_selector})
        return self.async_show_form(
            step_id="provider",
            data_schema=self.add_suggested_values_to_schema(schema, self._draft),
            errors=errors,
        )

    async def async_step_model(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Choose a model for the selected provider, or use its default."""
        if user_input is not None:
            model = user_input.get(CONF_MODEL, "").strip()
            if model:
                self._draft[CONF_MODEL] = model
            else:
                self._draft.pop(CONF_MODEL, None)
            return self._finish()
        models = (self._inventory or {}).get(self._draft[CONF_PROVIDER], [])
        model_selector: type[str] | SelectSelector = (
            SelectSelector(
                SelectSelectorConfig(
                    options=models, custom_value=True, mode=SelectSelectorMode.DROPDOWN
                )
            )
            if models
            else str
        )
        schema = probatio.Schema({probatio.Optional(CONF_MODEL): model_selector})
        return self.async_show_form(
            step_id="model",
            data_schema=self.add_suggested_values_to_schema(schema, self._draft),
        )

    @callback
    def _finish(self) -> SubentryFlowResult:
        """Persist the usage after checking the current allowlist again."""
        entry = self._get_entry()
        if self._draft[CONF_PROFILE] not in self._allowed_profiles():
            return self.async_abort(reason="profile_not_allowed")
        name = self._draft[CONF_NAME]
        if self._name_in_use(name):
            return self.async_abort(reason="name_exists")
        data = {key: value for key, value in self._draft.items() if key != CONF_NAME}
        if self.source == "user":
            return self.async_create_entry(
                title=name, data=data, unique_id=name.casefold()
            )
        return self.async_update_and_abort(
            entry,
            self._get_reconfigure_subentry(),
            title=name,
            unique_id=name.casefold(),
            data=data,
        )
